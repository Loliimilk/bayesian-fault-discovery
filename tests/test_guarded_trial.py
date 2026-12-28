"""Exercise one trial with a simulated cluster, a real journal and two full k6 fixtures."""
from contextlib import nullcontext
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from bootstrap_kind import NAMESPACE, NODE, CheckError
import guarded_trial as gt
import kind_delay as kd
import load_evidence as evidence
import load_observer as observer
import record_run as rr
from test_delay_session import Lab, SPACE, PAIR, UID, HEAD
from test_load_evidence import RUN, POD, SCRIPT, SETUP, capture


SINGLE = next(SPACE.commands())


class Trial(unittest.TestCase):
    def replace(self, module, name, *args, **kwargs):
        handle = patch.object(module, name, *args, **kwargs)
        self.addCleanup(handle.stop)
        return handle.start()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "contracts").mkdir()
        (self.root / "contracts/targets.json").write_bytes((rr.ROOT / "contracts/targets.json").read_bytes())
        self.replace(rr, "ROOT", self.root)
        self.folder = self.root / "runs/attempts" / RUN
        self.archive = self.root / "runs/load" / RUN
        self.delays = self.root / "runs/delays" / RUN
        script = rr.directory(RUN) / "inputs/load/store.js"
        script.parent.mkdir(parents=True)
        script.write_bytes(SCRIPT)
        self.net = Lab()
        for pod in self.net.store:
            pod["spec"]["containers"] = [{"name": "service", "image": "fixture"}]
        self.clock = self.net.clock
        self.clock.ms = 1000
        self.clock.monotonic = lambda: self.clock.ms / 1000
        self.clock.time_ns = lambda: self.clock.now() * 1_000_000
        self.clock.sleep = lambda seconds: self.clock.wait(round(seconds * 1000))
        self.replace(observer, "time", self.clock)
        self.lab = Mock(kubectl=["kubectl"])
        self.lab.run.return_value = UID
        self.lab.kube.side_effect = self.kube
        self.lab.docker.side_effect = lambda *a: self.clock.now()
        self.store = Mock(uid=UID, lab=self.lab)
        self.store.snapshot.return_value = self.net.expected
        self.lock = self.replace(gt, "locked_lab", return_value=nullcontext(self.lab))
        self.replace(gt, "Store", return_value=self.store)
        self.replace(kd, "Store", return_value=self.store)
        self.replace(kd, "Clock", return_value=self.clock)
        self.replace(kd, "KindNetwork", return_value=self.net)
        self.replace(kd.chaos, "verify_release", return_value=dict(store_namespace_uid=UID, pods={}))
        self.replace(kd.pd, "namespace_opt_in")
        before = dict(targets=self.net.expected, node="node", monitor={"Pod": "prom"}, objects={}, bindings={},
                      engine=dict(swap_in_pages=0, swap_out_pages=0, memory_high_events=0))
        self.ready = self.replace(gt.cr, "verify_store", return_value=before)
        self.source = dict(commit="a"*40, tree="b"*40, dirty=False)
        self.replace(rr, "source", return_value=self.source)
        self.verify = self.replace(rr, "verify")
        self.submit = self.replace(gt.kind_load.subprocess, "run", side_effect=self.create)
        self.replace(gt.load_export, "start_reader", side_effect=self.reader)
        self.prefix = self.replace(gt.load_export, "_kubectl")
        self.replace(evidence, "inventory", return_value=self.net.expected)
        self.replace(evidence, "topology", return_value={})
        self.replace(evidence, "_configuration", return_value={})
        self.replace(evidence, "copy_capture", side_effect=self.export)
        self.metrics = self.replace(evidence, "_metrics", return_value={"problems": []})
        self.replace(evidence, "_audit_journals", return_value={"settled": True,
                                                               "order": {"counts": {"confirmed": 720}}})
        cd = gt.cooldown
        self.replace(cd, "Clock", return_value=self.clock)
        self.replace(cd, "inventory_check", return_value=before["targets"])
        self.replace(cd, "probe", return_value=dict.fromkeys(cd.ROLES, 10))
        self.replace(cd, "forward", return_value=nullcontext("monitor"))
        self.replace(cd, "sample", return_value={"identity": {"uid": UID}, "ages_ms": {"metric": 10}})
        self.restore = self.replace(cd.recover_store, "restore")
        self.lose_generator = self.lose_job = False
        self.configure(PAIR)

    def configure(self, command):
        self.plan = rr.plan(RUN, rr.utc(), self.source, "3.12.0", 42, list(command.delays_ms))
        self.docs = gt.kind_load._documents(self.plan, SCRIPT)
        self.verify.return_value = self.plan, {"passed": True, "stage_sha256": HEAD}, HEAD
        self.preview = (rr.digest(kd.pd.build_plan(RUN, command, UID, self.net.expected, self.net.store))
                        if command.active_count else None)
        self.files = capture(self.plan, False)
        self.prefix.return_value = self.files["events.jsonl"][:4096]

    def create(self, *args, **kwargs):
        doc = json.loads(kwargs["input"])
        meta = doc["metadata"]
        if doc["kind"] == "Job":
            self.assertTrue((self.folder / "submission.json").exists())
            if self.lose_job:
                raise TimeoutError("lost reply")
        meta["uid"] = "uid-" + doc["kind"]
        return Mock(returncode=0, stdout=rr.encode(doc))

    def reader(self, lab, plan, uids, directory):
        gt.write(directory, "reader", dict(uid="reader", namespace=self.docs[0]["metadata"]["name"]))
        return "reader"

    def kube(self, action, resource, *args):
        ns = self.docs[0]["metadata"]["name"]
        if resource == "configmap":
            doc = deepcopy(self.docs[1])
            doc["metadata"]["uid"] = "uid-ConfigMap"
        elif resource == "pods":
            reader = dict(metadata=dict(name="capture-reader", uid="reader", namespace=ns),
                          status=dict(phase="Running"))
            job = self.docs[-1]
            pod = deepcopy(job["spec"]["template"])
            pod["metadata"].update(uid=POD, namespace=ns,
                                   ownerReferences=[dict(controller=True, kind="Job", uid="uid-Job")])
            pod["spec"]["nodeName"] = NODE
            done = self.clock.ms >= 95_000
            state = {"terminated": {"exitCode": 0}} if done else {"running": {}}
            runtime = dict(name="k6", ready=True, restartCount=0, imageID="image", containerID="id", state=state)
            pod["status"] = dict(phase="Succeeded" if done else "Running", containerStatuses=[runtime])
            if self.lose_generator and self.clock.ms > 6000:
                pod["metadata"]["uid"] = "replacement"
            doc = dict(items=[reader, pod, *self.net.store])
        elif resource == "job":
            doc = dict(metadata=dict(uid="uid-Job"), status=dict(succeeded=1,
                       conditions=[dict(type="Complete", status="True")]))
        elif resource == "node":
            doc = dict(metadata=dict(uid="node"))
        elif resource == "crds":
            doc = {"items": []}
        else:
            raise AssertionError(resource)
        return json.dumps(doc)

    def export(self, lab, plan, uids, uid, directory):
        self.assertFalse(self.net.rows)
        self.assertEqual(uid, POD)
        names = {}
        for suffix, raw in self.files.items():
            name = uid + "." + suffix
            rr.publish(directory / name, raw)
            names[name] = sha256(raw).hexdigest()
        return names

    def execute(self):
        return gt.run("default", RUN, HEAD, plan_sha256=self.preview, opt_in=NAMESPACE,
                      confirm="create-and-restore-test-orders")

    def read(self, name):
        return json.loads((self.folder / (name + ".json")).read_bytes())

    def completed(self, command):
        self.configure(command)
        final = self.execute()
        self.assertEqual(final, self.read("result"))
        self.assertEqual(final["budget_units"], int(command.active_count > 0))
        self.assertEqual((final["C"], final["command_id"]), (command.cost, command.command_id))
        self.assertEqual(final["start"], "confirmed")
        self.assertTrue(final["recovered"])
        self.assertFalse(final["review_required"])
        self.assertEqual(len(self.net.deleted), command.active_count)
        self.assertEqual(self.submit.call_count, 4)
        self.assertEqual(self.prefix.call_count, 1)
        self.lock.assert_called_once_with("default", check_resources=True, existing_only=True)
        self.restore.assert_called_once()
        self.assertEqual(len(self.restore.call_args.args[1][0]), 720)
        score = self.read("archive")["score"]
        anchor = SETUP + (1000 if command.active_count else 15000)
        self.assertEqual(score["window_ms"], [anchor + 5000, anchor + 45000])
        self.assertEqual(self.metrics.call_args.args[2], (anchor + 50000) / 1000)
        self.assertEqual([o["A"] for o in score["operations"].values()], [320, 320])
        self.assertEqual(score["mode"], "fault" if command.active_count else "control")
        return final

    def test_control_is_free(self):
        self.assertTrue(self.completed(SPACE.control)["control_pass"])
        self.assertFalse(self.delays.exists())

    def test_single_fault_costs_one(self):
        self.completed(SINGLE)

    def test_pair_costs_one_and_replays_both_observations(self):
        result = self.completed(PAIR)
        args = self.archive, self.plan, HEAD, self.docs, result["archive_sha256"]
        self.assertEqual(gt.replay(RUN, HEAD, result["archive_sha256"]), self.read("archive"))
        path = self.delays / "0002.json"
        path.write_bytes(path.read_bytes() + b" ")
        with self.assertRaises(CheckError):
            evidence.verify(*args)

    def test_disappearing_generator_during_exposure_cleans_both(self):
        self.lose_generator = True
        with self.assertRaisesRegex(CheckError, "Lost or replaced"):
            self.execute()
        self.assertEqual(len(self.net.deleted), 2)
        self.assertEqual(self.read("blocked")["budget_units"], 1)
        self.restore.assert_not_called()

    def test_storage_error_while_active_cleans_both(self):
        publish = rr.publish

        def fail(path, raw):
            if path.parent == self.delays and json.loads(raw).get("event") == "joint":
                raise OSError("disk full")
            publish(path, raw)

        self.replace(rr, "publish", side_effect=fail)
        with self.assertRaises(OSError):
            self.execute()
        self.assertEqual(len(self.net.deleted), 2)
        self.assertEqual(self.read("started")["budget_units"], 1)
        self.assertFalse((self.folder / "result.json").exists())

    def test_job_ack_is_not_a_start(self):
        self.prefix.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.execute()
        self.assertEqual(self.read("job")["job_uid"], "uid-Job")
        self.assertEqual(self.read("blocked")["start"], "unknown")
        self.assertIsNone(self.read("blocked")["budget_units"])
        self.assertFalse(self.net.deleted)
        with self.assertRaisesRegex(CheckError, "Unresolved"):
            self.execute()
        self.assertEqual(self.submit.call_count, 4)

    def test_unknown_submission_outcome_is_never_retried(self):
        self.lose_job = True
        with self.assertRaises(TimeoutError):
            self.execute()
        self.assertEqual(self.submit.call_count, 4)
        self.assertIsNone(self.read("blocked")["budget_units"])
        self.assertFalse((self.folder / "job.json").exists())

    def test_late_start_evidence_spends_budget_but_never_injects(self):
        self.clock.ms = 41_000
        with self.assertRaisesRegex(CheckError, "Too late"):
            self.execute()
        self.assertEqual(self.read("blocked")["budget_units"], 1)
        self.assertFalse(self.net.rows or self.net.deleted)

    def test_live_start_receipt_failure_never_injects_or_refunds(self):
        publish = rr.publish

        def fail(path, raw):
            if path.name == "started.json":
                raise OSError("failed receipt")
            publish(path, raw)

        self.replace(rr, "publish", side_effect=fail)
        with self.assertRaises(OSError):
            self.execute()
        self.assertEqual(self.read("blocked")["budget_units"], 1)
        self.assertFalse(self.net.rows or self.net.deleted)

    def test_failed_preparation_does_not_spend_budget(self):
        self.ready.side_effect = [self.ready.return_value, CheckError("store changed")]
        with self.assertRaises(CheckError):
            self.execute()
        self.assertEqual(self.read("blocked")["start"], "not_submitted")
        self.assertEqual(self.read("blocked")["budget_units"], 0)
        self.assertEqual(self.submit.call_count, 3)

    def test_one_missing_stream_withholds_score_without_refund(self):
        lines = self.files["events.jsonl"].splitlines(keepends=True)
        self.files["events.jsonl"] = b"".join(row for row in lines if json.loads(row).get("operation") != "browse")
        # A checkout start can independently establish the budget debit.
        self.prefix.return_value = self.files["events.jsonl"][:4096]
        result = self.execute()
        self.assertEqual(result["budget_units"], 1)
        self.assertTrue(result["review_required"])
        self.assertIsNone(result["D"])
        self.assertIsNone(result["K"])
        self.assertEqual(len(self.net.deleted), 2)

    def test_recovery_failure_blocks_even_a_scored_trial(self):
        self.restore.side_effect = CheckError("unknown payment")
        with self.assertRaises(CheckError):
            self.execute()
        self.assertEqual(self.read("archive")["score"]["K"], 0)
        self.assertEqual(self.read("blocked")["budget_units"], 1)
        self.assertFalse((self.folder / "result.json").exists())

    def test_failed_control_blocks_comparison_and_never_spends_budget(self):
        self.configure(SPACE.control)
        self.files = capture(self.plan, True)
        result = self.execute()
        self.assertEqual((result["budget_units"], result["K"]), (0, 1))
        self.assertTrue(result["review_required"])
        self.assertFalse(result["control_pass"])
        with self.assertRaisesRegex(CheckError, "requires review"):
            gt.check_previous()

    def test_observed_fault_breach_is_a_valid_measurement(self):
        self.files = capture(self.plan, True)
        result = self.execute()
        self.assertEqual(result["K"], 1)
        self.assertGreater(result["D"], 0)
        self.assertEqual(result["budget_units"], 1)
        self.assertIsNone(result["control_pass"])
        self.assertFalse(result["review_required"])

    def test_lost_checkout_stream_never_authorizes_restore(self):
        rows = self.files["events.jsonl"].splitlines(keepends=True)
        self.files["events.jsonl"] = b"".join(row for row in rows if json.loads(row).get("operation") != "checkout")
        with self.assertRaisesRegex(CheckError, "Incomplete checkout"):
            self.execute()
        self.assertIsNone(self.read("archive")["score"]["D"])
        self.assertEqual(self.read("blocked")["budget_units"], 1)
        self.assertEqual(len(self.net.deleted), 2)
        self.restore.assert_not_called()

    def test_monitoring_failure_does_not_change_client_score(self):
        self.metrics.return_value = {"problems": ["missing resource sample"]}
        result = self.execute()
        self.assertTrue(result["review_required"])
        self.assertEqual(result["K"], 0)
        self.assertEqual(result["budget_units"], 1)

    def test_expired_prelaunch_blocks_job(self):
        self.replace(gt, "time", Mock(monotonic=Mock(side_effect=[0, 20.001])))
        with self.assertRaisesRegex(CheckError, "expired"):
            self.execute()
        self.assertEqual(self.submit.call_count, 3)
        self.assertEqual(self.read("blocked")["start"], "not_submitted")

    def test_other_chaos_during_exposure_is_rejected(self):
        def interfere(lab, *, observing_network):
            if observing_network and len(self.net.rows) == 2:
                raise CheckError("foreign fault")

        self.replace(gt.cr, "check_chaos_resources", side_effect=interfere)
        with self.assertRaisesRegex(CheckError, "foreign fault"):
            self.execute()
        self.assertEqual(len(self.net.deleted), 2)
        self.assertEqual(self.read("blocked")["budget_units"], 1)

    def test_explicit_opt_in_before_lock(self):
        with self.assertRaises(CheckError):
            gt.run("default", RUN, HEAD, opt_in="other", confirm="create-and-restore-test-orders")
        self.lock.assert_not_called()

    def test_duplicate_run_id_cannot_start_again(self):
        self.completed(SPACE.control)
        with self.assertRaisesRegex(CheckError, "Existing load"):
            self.execute()
        self.assertEqual(self.submit.call_count, 4)

    def test_preview_mismatch_never_submits(self):
        self.preview = HEAD
        with self.assertRaises(CheckError):
            self.execute()
        self.submit.assert_not_called()

    def test_setup_partial_and_foreign_events_do_not_prove_start(self):
        setup, start = self.files["events.jsonl"].splitlines()[:2]
        self.assertIsNone(gt.read_start(setup + b"\n" + start[:-1], self.plan, POD))
        with self.assertRaises(CheckError):
            gt.read_start(setup + b"\n" + start + b"\n", self.plan, UID)


if __name__ == "__main__":
    unittest.main()
