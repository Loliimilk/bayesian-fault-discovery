"""One real search and filesystem journal with simulated guarded trial returns."""
from contextlib import contextmanager
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tools"))
import search_campaign as campaign
from bootstrap_kind import CheckError, NAMESPACE
from fault_discovery.client_score import Window, score_trial
from fault_discovery.gaussian_process import GPParameters
from test_gp_reference import store_space


rr, gt = campaign.rr, campaign.gt
PARAMS = GPParameters(store_space())
HEALTHY = Window(320, 0, (200,) * 320, None)
SLOW = Window(320, 0, (900,) * 320, None)


def read(path):
    return json.loads(path.read_bytes())


class Campaign(unittest.TestCase):
    def replace(self, module, name, **kwargs):
        handle = patch.object(module, name, **kwargs)
        self.addCleanup(handle.stop)
        return handle.start()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for name, raw in rr.inputs(ROOT):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
        self.replace(rr, "ROOT", new=self.root)
        self.replace(rr, "source", return_value=dict(commit="a"*40, tree="b"*40, dirty=False))
        self.lab = Mock()
        self.lab.run.return_value = "store"
        self.locked = False
        self.lock = self.replace(campaign, "locked_lab", side_effect=self.exclusive)
        self.replace(campaign, "check_host")
        self.replace(gt, "Store")
        self.ready = self.replace(gt.cr, "verify_store")
        self.preview = self.replace(campaign.pd, "preview_under_lock", side_effect=self.preview_plan)
        self.execute = self.replace(gt, "run_under_lock", side_effect=self.simulate)
        self.replay = self.replace(gt, "replay", side_effect=self.export)
        self.review = Mock(side_effect=lambda report: report["plan_sha256"])
        self.responses = {}
        self.problems = {}
        self.calls = []
        self.failure = None

    @contextmanager
    def exclusive(self, *args, **kwargs):
        self.assertFalse(self.locked)
        self.locked = True
        try:
            yield self.lab
        finally:
            self.locked = False

    @property
    def folder(self):
        item, = (self.root / "runs/searches").iterdir()
        return item

    def launch(self, budget=4, **options):
        args = dict(seed=42, budget=budget, review=self.review, opt_in=NAMESPACE,
                    confirm="create-and-restore-test-orders")
        return campaign.run("default", PARAMS, **{**args, **options})

    def preview_plan(self, lab, run_id, head, opt_in):
        self.assertIs(lab, self.lab)
        self.assertTrue(self.locked)
        self.assertEqual(opt_in, NAMESPACE)
        return dict(plan_sha256=rr.digest(run_id), readiness_sha256=head)

    def simulate(self, lab, run_id, head, *, plan_sha256, opt_in, confirm):
        self.assertTrue(self.locked)
        self.assertIs(lab, self.lab)
        plan, _, _ = rr.verify(run_id, head)
        command = campaign.pd.DelayCommand(PARAMS.space, tuple(plan["delays_ms"]))
        fault = bool(command.active_count)
        i = len(self.calls)
        if (self.root / "runs/searches").exists():
            step, = self.folder.glob(f"{i:04d}-*")
        else:
            step = self.root / "runs/optimizer-controls" / run_id
        decision = read(step / "decision.json")
        self.assertEqual(decision["command_id"], command.command_id)
        self.assertEqual(decision["run_id"], run_id)
        self.assertEqual(read(step / "admission.json")["readiness_sha256"], head)
        self.assertEqual(plan_sha256, rr.digest(run_id) if fault else None)
        if i:
            self.assertTrue((self.calls[-1] / "outcome.json").is_file())
        self.calls.append(step)
        attempt = self.root / "runs/attempts" / run_id
        if fault and self.failure == "before":
            raise TimeoutError
        gt.write(attempt, "submission", dict(run_id=run_id))
        if fault and self.failure == "unknown":
            raise TimeoutError
        gt.write(attempt, "started", dict(run_id=run_id, start="confirmed"))
        if fault and self.failure == "started":
            raise KeyboardInterrupt
        browse, checkout = self.responses.get(i, (HEALTHY, HEALTHY))
        score = score_trial(browse=browse, checkout=checkout)
        score.update(run_id=run_id, mode="fault" if fault else "control", manifest_sha256=plan["manifest_sha256"])
        self.archive = dict(score=score, archive_sha256=rr.digest(score),
                            telemetry_problems=self.problems.get(i, []))
        passed = None if fault else score["control_client_pass"]
        review = passed is False or score["D"] is None or bool(self.archive["telemetry_problems"])
        result = dict(run_id=run_id, command_id=command.command_id, C=command.cost,
                      start="confirmed", recovered=True, review_required=review, control_pass=passed,
                      K=score["K"], D=score["D"], archive_sha256=rr.digest(score), budget_units=int(fault))
        gt.write(attempt, "result", result)
        return result

    def export(self, run_id, head, digest):
        self.assertTrue(self.locked)
        self.assertEqual(read(self.calls[-1] / "receipt.json")["archive_sha256"], digest)
        if self.failure == "replay" and len(self.calls) == 2:
            self.archive["score"]["manifest_sha256"] = "foreign"
        return self.archive

    def test_standalone_control_replays_under_lock_without_a_search(self):
        def control(lab, step, search, role):
            self.assertTrue(self.locked)
            self.assertIsNone(search)
            self.assertEqual(role, "control")
            return PARAMS.space.control

        result = campaign.run_control("default", optimizer=control, seed=42, opt_in=NAMESPACE,
                                      confirm="create-and-restore-test-orders")
        self.assertTrue(result["control_pass"])
        self.assertEqual(result["budget_units"], 0)
        self.assertFalse((self.root / "runs/searches").exists())
        self.preview.assert_not_called()
        self.replay.assert_called_once()

    def test_optimizer_mismatch_stops_before_fault_admission(self):
        propose = Mock(return_value=PARAMS.space.control)
        with self.assertRaisesRegex(CheckError, "Unverified optimizer"):
            self.launch(optimizer=propose)
        self.assertEqual([call.args[-1] for call in propose.call_args_list], ["opening", "fault"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(read(self.folder / "interrupted.json")["spent"], 0)
        self.preview.assert_not_called()

    def test_bracketing_controls_and_early_hit_do_not_shorten_search(self):
        self.responses[1] = (HEALTHY, SLOW)
        summary = self.launch()
        self.lock.assert_called_once_with("default", check_resources=True, existing_only=True)
        self.assertFalse(self.locked)
        self.assertEqual(summary, read(self.folder / "summary.json"))
        self.assertTrue(summary["comparison_eligible"])
        self.assertEqual((summary["spent"], summary["usable"], summary["breaches"]), (4, 4, 1))
        self.assertEqual(self.review.call_count, 4)
        self.assertEqual(self.ready.call_count, 6)
        decisions = [read(step / "decision.json") for step in self.calls]
        self.assertEqual([d["role"] for d in decisions], ["opening"] + ["fault"]*4 + ["closing"])
        self.assertEqual([d["spent"] for d in decisions], [0, 0, 1, 2, 3, 4])
        self.assertEqual(len({d["run_id"] for d in decisions}), 6)
        self.assertEqual(len({d["command_id"] for d in decisions[1:-1]}), 4)
        self.assertEqual(decisions[4]["decision"]["training"], [1, 2, 3])
        self.assertEqual(len(read(self.folder / "first-model.json")["order"]), 1428)
        self.assertEqual(len(read(self.folder / "search.json")["order"]), 1430)

    def test_both_routes_must_meet_minimum_and_equality_is_accepted(self):
        edge = Window(304, 0, (500,)*304, None)
        self.responses[0] = (edge, edge)
        self.responses[1] = (Window(303, 0, (150,)*303, None), HEALTHY)
        self.assertTrue(self.launch(budget=1)["comparison_eligible"])

    def test_opening_shortfall_stops_before_fault(self):
        self.responses[0] = (HEALTHY, Window(303, 0, (150,)*303, None))
        result = self.launch()
        self.assertEqual(result["controls"], dict(opening=False, closing=None))
        self.assertEqual(result["spent"], 0)
        self.assertFalse(result["comparison_eligible"])
        self.review.assert_not_called()
        self.assertEqual(len(self.calls), 1)

    def test_failed_closing_preserves_descriptive_results(self):
        self.responses[1] = (SLOW, HEALTHY)
        self.responses[3] = (HEALTHY, SLOW)
        result = self.launch(budget=2)
        self.assertEqual(result["controls"], dict(opening=True, closing=False))
        self.assertEqual((result["spent"], result["breaches"]), (2, 1))
        self.assertFalse(result["comparison_eligible"])
        self.assertTrue((self.calls[-1] / "outcome.json").is_file())

    def test_missing_opening_route(self):
        self.responses[0] = (None, HEALTHY)
        self.assertEqual(self.launch()["reason"], "opening_review")
        self.assertEqual(len(self.calls), 1)

    def test_no_usable_observations_charge_the_first_attempt_and_stop(self):
        self.responses[1] = (None, None)
        result = self.launch()
        self.assertEqual((result["spent"], result["usable"], result["breaches"]), (1, 0, 0))
        self.assertFalse(result["comparison_eligible"])
        self.assertEqual(result["reason"], "fault_review")
        self.assertIsNone(result["controls"]["closing"])
        self.assertFalse((self.folder / "first-model.json").exists())

    def test_telemetry_review_stops_before_next_decision(self):
        self.problems[1] = ["missing sample"]
        result = self.launch()
        self.assertFalse(result["comparison_eligible"])
        self.assertEqual((result["spent"], result["usable"], len(self.calls)), (1, 0, 2))

    def test_unknown_submission_is_not_refunded_or_retried(self):
        self.failure = "unknown"
        with self.assertRaises(TimeoutError):
            self.launch()
        row = read(self.folder / "interrupted.json")
        self.assertEqual((row["start"], row["confirmed_spent"]), ("unknown", 0))
        self.assertIsNone(row["spent"])
        self.assertEqual(row["pending"][0], "fault")
        self.assertFalse(row["comparison_eligible"])
        self.assertFalse((self.folder / "summary.json").exists())
        self.assertFalse(self.locked)
        with self.assertRaises(CheckError):
            self.launch()
        self.assertEqual(len(self.calls), 2)

    def test_interruption_after_start_charges_once_without_closing(self):
        self.failure = "started"
        with self.assertRaises(KeyboardInterrupt):
            self.launch()
        row = read(self.folder / "interrupted.json")
        self.assertEqual((row["start"], row["confirmed_spent"]), ("confirmed", 1))
        self.assertEqual(len(self.calls), 2)

    def test_failure_before_submission_not_charged(self):
        self.failure = "before"
        with self.assertRaises(TimeoutError):
            self.launch()
        row = read(self.folder / "interrupted.json")
        self.assertEqual((row["start"], row["confirmed_spent"]), ("not_submitted", 0))
        with self.assertRaises(CheckError):
            self.launch()

    def test_receipt_saved_before_foreign_replay_rejected(self):
        self.failure = "replay"
        with self.assertRaises(CheckError):
            self.launch()
        self.assertTrue((self.calls[-1] / "receipt.json").is_file())
        self.assertFalse((self.calls[-1] / "outcome.json").exists())
        self.assertEqual(read(self.folder / "interrupted.json")["confirmed_spent"], 1)

    def test_review_must_match_each_preview(self):
        self.review.side_effect = lambda _: "rejected"
        with self.assertRaises(CheckError):
            self.launch()
        self.assertEqual(len(self.calls), 1)
        self.assertTrue((self.folder / "0001-fault/preview.json").is_file())

    def test_readiness_failure_is_recorded_before_submission(self):
        self.ready.side_effect = CheckError("store unavailable")
        with self.assertRaises(CheckError):
            self.launch()
        run = read(self.folder / "0000-opening/decision.json")["run_id"]
        self.assertFalse(read(rr.directory(run) / "readiness.json")["passed"])
        self.execute.assert_not_called()

    def test_decision_write_failure_prevents_launch(self):
        publish = rr.publish

        def fail_decision(path, raw):
            if path.name == "decision.json" and "fault" in path.parent.name:
                raise OSError("no space")
            publish(path, raw)

        self.replace(rr, "publish", side_effect=fail_decision)
        with self.assertRaises(OSError):
            self.launch()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(read(self.folder / "interrupted.json")["spent"], 0)
        self.assertFalse((self.folder / "summary.json").exists())

    def test_changed_namespace_during_review_stops_before_load(self):
        def changed(report):
            self.lab.run.return_value = "replacement"
            return report["plan_sha256"]

        with self.assertRaises(CheckError):
            self.launch(review=changed)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(read(self.folder / "interrupted.json")["spent"], 0)

    def test_changed_control_flag_cannot_admit_a_short_window(self):
        self.responses[0] = (Window(303, 0, (200,)*303, None), HEALTHY)

        def inconsistent(*args, **kwargs):
            result = self.simulate(*args, **kwargs)
            self.archive["score"]["control_client_pass"] = True
            return {**result, "control_pass": True, "review_required": False}

        self.execute.side_effect = inconsistent
        with self.assertRaises(CheckError):
            self.launch()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(read(self.folder / "interrupted.json")["spent"], 0)

    def test_no_writes_without_explicit_opt_in(self):
        for args in (dict(opt_in="other"), dict(confirm=""), dict(review=None)):
            with self.assertRaises(CheckError):
                self.launch(**args)
        self.lock.assert_not_called()
        self.assertFalse((self.root / "runs").exists())
