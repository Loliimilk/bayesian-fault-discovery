"""Exercise recovery admission without a Kubernetes cluster or a writable database."""
from contextlib import nullcontext, redirect_stdout
from copy import deepcopy
from hashlib import sha256
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from bootstrap_kind import CheckError
import cooldown as cd
import kind_cooldown as kc
import record_run as rr
import recover_store as rs
import trial_store as data
from test_plan_delay import HEAD, RUN, UID
from test_telemetry import TARGETS, samples, first
from test_trial_state import matched


KEY = RUN + ":checkout:0"


class Clock:
    ms = 0

    def tick(self):
        return self.ms

    def wait(self, milliseconds):
        self.ms += milliseconds


def good():
    return {"identity": {"uid": UID}, "ages_ms": {"gateway/up": 10_000}}


class Timing(unittest.TestCase):
    def setUp(self):
        self.clock, self.log = Clock(), {}
        self.sample, self.start = Mock(side_effect=good), Mock(return_value=RUN)
        self.guard = cd.Guard(self.clock, self.sample, self.log.__setitem__)

    def test_exact_minimum_and_one_use(self):
        with self.assertRaises(CheckError):
            self.guard.launch(self.start)
        result = self.guard.wait()
        self.assertEqual((result["observations"], result["span_ms"]), (13, 60_000))
        self.assertEqual([v["end_ms"] for k, v in self.log.items() if k.startswith("sample")],
                         list(range(0, 60_001, 5000)))
        self.clock.wait(20_000)
        self.assertEqual(self.guard.launch(self.start), RUN)
        self.assertEqual(self.sample.call_count, 14)
        with self.assertRaises(CheckError):
            self.guard.launch(self.start)
        with self.assertRaises(CheckError):
            self.guard.wait()
        self.start.assert_called_once_with()

    def test_failure_after_twelve_resets_streak(self):
        self.sample.side_effect = [good()] * 12 + [CheckError("busy")] + [good()] * 13
        result = self.guard.wait()
        self.assertEqual((result["observations"], result["elapsed_ms"]), (26, 125_000))
        self.assertEqual(self.log["sample-013"]["error"], "busy")

    def test_changed_identity_cannot_extend_streak(self):
        other = dict(good(), identity={"uid": RUN})
        self.sample.side_effect = [good(), other] + [other] * 13
        self.assertEqual(self.guard.wait()["observations"], 15)

    def test_invalid_freshness_or_missing_values(self):
        for age in (-1, 10001, None, False, float("nan"), float("inf")):
            with self.subTest(age=age):
                self.sample.side_effect = [dict(good(), ages_ms={"valid": 1, "other": age})]
                self.assertIsNone(self.guard.observe("probe", 1, 10, None)[1])

    def test_stalled_clock_or_slow_checks_never_grant_a_late_permit(self):
        self.clock.wait = Mock()
        with self.assertRaises(CheckError):
            self.guard.wait()
        clock = Clock()

        def slow():
            clock.wait(10_000)
            return good()

        guard = cd.Guard(clock, slow, self.log.__setitem__)
        with self.assertRaises(CheckError):
            guard.wait()
        self.assertIn("timeout", self.log)
        self.assertIsNone(guard.ready)

    def test_hard_timeout(self):
        self.sample.side_effect = OSError("down")
        with self.assertRaises(CheckError):
            self.guard.wait()
        self.assertEqual(self.clock.tick(), 180_000)
        self.assertEqual(self.log["timeout"]["consecutive"], 0)

    def test_failed_or_expired_final_check_consumes_permit(self):
        for error in (CheckError("unready"), dict(good(), identity="changed"), good()):
            with self.subTest(error=error):
                guard = cd.Guard(self.clock, good, self.log.__setitem__)
                guard.wait()

                def check():
                    if isinstance(error, Exception):
                        raise error
                    if error == good():
                        self.clock.wait(20_001)
                    return error

                guard.sample = check
                with self.assertRaises(CheckError):
                    guard.launch(self.start)
                self.assertIsNone(guard.ready)
        self.start.assert_not_called()

    def test_evidence_failure_blocks_start(self):
        self.guard.wait()
        self.guard.save = Mock(side_effect=OSError("disk full"))
        with self.assertRaises(OSError):
            self.guard.launch(self.start)
        self.start.assert_not_called()


def events():
    return [rr.encode(dict(run_id=RUN, capture_id=UID, operation="checkout",
                           iteration=i, type=kind, status=status))
            for i, status in enumerate((201, 0)) for kind in ("start", "terminal")]


class Evidence(unittest.TestCase):
    def test_timeout_keeps_ownership_without_acknowledgment(self):
        self.assertEqual(cd.checkout_keys(RUN, UID, events()), ({KEY, RUN + ":checkout:1"}, {KEY}))

    def test_incomplete_repeated_and_foreign_events(self):
        for lines in (events()[:-1], events() + events(), [events()[0].replace(UID.encode(), RUN.encode())],
                      [line.replace(b'"iteration":0', b'"iteration":720') for line in events()]):
            with self.assertRaises(CheckError):
                cd.checkout_keys(RUN, UID, lines)

    def test_bind_archive_to_readiness_capture_and_delay_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(rr, "ROOT", Path(tmp)), \
                patch.object(rr, "verify") as verify, patch.object(rr, "source", return_value="revision"):
            manifest = dict(source="revision", delays_ms=[0] * 11, manifest_sha256=HEAD)
            verify.return_value = manifest, dict(passed=True, stage_sha256=HEAD), HEAD
            root = Path(tmp) / "runs/load" / RUN
            root.mkdir(parents=True)
            ctx = dict(namespace_uid=UID, manifest_sha256=HEAD, run_id=RUN, node_uid=UID,
                       before=TARGETS, after=TARGETS, bindings_before={}, bindings_after={},
                       generator=dict(uid=UID, exit_code=0))
            initial = dict(node=UID, targets=TARGETS, bindings={})
            lines = root / (UID + ".events.jsonl")
            lines.write_bytes(b"".join(events()))
            (root / "context.json").write_bytes(rr.encode(ctx))
            (root / "initial.json").write_bytes(rr.encode(initial))
            files = {f.name: sha256(f.read_bytes()).hexdigest() for f in root.iterdir()}
            archive = dict(files=files, run_id=RUN, version=1, capture_id=UID, readiness_sha256=HEAD)
            (root / "archive.json").write_bytes(rr.encode(archive))
            args = Mock(uid=UID), RUN, HEAD, rr.digest(archive)
            self.assertEqual(rs.evidence(*args)[0], initial)
            manifest["delays_ms"][2] = 150
            with self.assertRaises(FileNotFoundError):
                rs.evidence(*args)
            seal = Path(tmp) / "runs/delays" / RUN / "complete.json"
            seal.parent.mkdir(parents=True)
            seal.write_bytes(rr.encode({"run_id": RUN, "removed": True}))
            self.assertEqual(rs.evidence(*args)[1][1], {KEY})
            lines.write_bytes(b"")
            with self.assertRaises(CheckError):
                rs.evidence(*args)


class Restore(unittest.TestCase):
    def setUp(self):
        self.state, self.manifest = data.baseline()
        matched(self.state)
        for owner, table in data.JOURNALS.items():
            self.state[owner][table][0]["idempotency_key"] = KEY
        self.order = self.state["order"]["orders"][0]
        self.payment = self.state["payment"]["authorizations"][0]
        self.confirmed = deepcopy(self.order)
        self.store = Mock()
        self.store.run_in.side_effect = self.run_in
        self.saved, self.recheck = {}, Mock()
        self.queries = {k: Mock(return_value=True) for k in data.JOURNALS}
        self.locks = self.enter_patch(rs, "locked", side_effect=lambda *a: nullcontext((self.queries, {})))
        self.read = self.enter_patch(rs, "snapshot", side_effect=lambda *a: deepcopy(self.state))
        self.write = self.enter_patch(rs.trial_sql, "apply", side_effect=self.delete)

    def enter_patch(self, obj, name, **kwargs):
        handle = patch.object(obj, name, **kwargs)
        self.addCleanup(handle.stop)
        return handle.start()

    def run_in(self, targets, owner, script, stdin=None):
        self.assertIn("before", self.saved)
        if script == "recovery.py":
            self.assertEqual((owner, json.loads(stdin)), ("order", KEY))
            self.order.update(self.confirmed)
            return rr.encode({"recovered": 1})
        self.assertEqual(script, "journal_audit.py")
        fn = data.order_summary if owner == "order" else data.payment_summary
        return rr.encode(fn(self.state[owner][data.JOURNALS[owner]]))

    def delete(self, queries, expected, changes, mode):
        self.assertIn("export", self.saved)
        self.assertEqual(mode, "restore")
        for owner, table in data.JOURNALS.items():
            self.assertEqual(changes[table], self.state[owner][table])
            self.state[owner][table].clear()

    def restore(self, save=None):
        return rs.restore(self.store, ({KEY}, {KEY}), Mock(return_value=TARGETS),
                          save or self.saved.__setitem__, self.recheck)

    def pending(self):
        self.order.update(status="pending", http_status=None, authorization_id=None, response=None)

    def test_export_before_deletion_and_read_after_commit(self):
        self.assertEqual(len(self.restore()), 5)
        self.assertEqual(list(self.saved), ["before", "reconciled", "export", "commit-order",
                                          "commit-payment", "restored"])
        self.assertEqual(self.locks.call_count, 3)
        self.recheck.assert_not_called()

    def test_pending_order_only_uses_existing_payment(self):
        self.pending()
        self.restore()
        self.assertEqual(self.saved["before"]["state"]["order"]["orders"][0]["status"], "pending")
        self.assertEqual(self.saved["reconciled"]["recovered"], [KEY])
        self.assertEqual(self.saved["export"]["state"]["order"]["orders"][0], self.confirmed)
        self.recheck.assert_called_once_with(1)

    def test_from_late_payment_to_one_permit(self):
        self.pending()
        self.store.uid = UID
        clock, start = Clock(), Mock(return_value=RUN)
        before = dict.fromkeys(kc.ROLES, 10)
        initial = dict(node=UID, targets=TARGETS, bindings={}, monitor={"Pod": UID})
        state = dict(initial, objects={("Service", "order"): UID}, engine=dict(
            swap_in_pages=0, swap_out_pages=0, memory_high_events=0))

        def publish(path, raw):
            self.saved[path.stem] = json.loads(raw)
            with path.open("xb") as file:
                file.write(raw)

        def counters(*args):
            if "reconciled" in self.saved:
                return dict(before, payment=11)
            return before

        with tempfile.TemporaryDirectory() as tmp, patch.object(rr, "ROOT", Path(tmp)), \
                patch.object(rr, "publish", side_effect=publish), patch.object(kc, "inventory_check", return_value=TARGETS), \
                patch.object(rs, "evidence", return_value=(initial, ({KEY}, set()))), \
                patch.object(kc, "probe", side_effect=counters), patch.object(kc.cr, "snapshot", return_value=state), \
                patch.object(kc, "forward", return_value=nullcontext("monitor")), \
                patch.object(kc.cr, "clock", return_value=60), patch.object(kc.telemetry, "query", return_value=samples()):
            args = dict(confirm="restore-issued-checkouts", launch=start, clock=clock)
            self.assertEqual(kc.recover_under_lock(self.store, RUN, HEAD, HEAD, **args), RUN)
            with self.assertRaises(FileExistsError):
                kc.recover_under_lock(self.store, RUN, HEAD, HEAD, **args)
        self.assertEqual(clock.tick(), 70_000)
        self.assertEqual(self.saved["stable"]["consecutive"], 13)
        self.assertEqual(len(self.saved["prelaunch-001"]["sample"]["ages_ms"]), 57)
        self.assertEqual(self.saved["before"]["acknowledged"], [])
        start.assert_called_once_with()

    def test_missing_or_mismatched_payment_blocks_repair(self):
        self.pending()
        self.payment["amount_cents"] += 1
        with self.assertRaises((ValueError, RuntimeError)):
            self.restore()
        self.state["payment"]["authorizations"].clear()
        with self.assertRaises(CheckError):
            self.restore()
        self.store.run_in.assert_not_called()
        self.write.assert_not_called()

    def test_foreign_or_missing_acknowledged_order_blocks_repair(self):
        self.order["idempotency_key"] = self.payment["idempotency_key"] = RUN + ":checkout:1"
        with self.assertRaises(CheckError):
            self.restore()
        self.state["order"]["orders"].clear()
        self.state["payment"]["authorizations"].clear()
        with self.assertRaises(CheckError):
            self.restore()
        self.write.assert_not_called()

    def test_reference_drift_is_never_reseeded(self):
        self.state["inventory"]["stock"].pop()
        with self.assertRaises(RuntimeError):
            self.restore()
        self.write.assert_not_called()

    def test_export_failure_never_deletes(self):
        def save(key, value):
            if key == "export":
                raise OSError("disk full")
            self.saved[key] = value

        with self.assertRaises(OSError):
            self.restore(save)
        self.write.assert_not_called()

    def test_second_commit_failure_never_retries(self):
        self.queries["payment"].return_value = False
        with self.assertRaises(CheckError):
            self.restore()
        self.assertIn("commit-order", self.saved)
        self.assertNotIn("restored", self.saved)
        self.write.assert_called_once()

    def test_postcommit_drift_blocks_success(self):
        empty, _ = data.baseline()
        self.read.side_effect = [deepcopy(self.state), deepcopy(self.state), empty, deepcopy(self.state)]
        with self.assertRaises(RuntimeError):
            self.restore()
        self.assertNotIn("restored", self.saved)


class Observation(unittest.TestCase):
    def test_native_freshness_boundary_and_missing_series(self):
        rows = samples()
        native = first(rows, kc.telemetry.POD_CPU)["values"]
        native.pop()
        ages = cd.freshness(TARGETS, rows, 60)
        self.assertEqual((len(ages), max(ages.values())), (57, 10_000))
        native[-1][0] -= 0.001
        with self.assertRaises(CheckError):
            cd.freshness(TARGETS, rows, 60)
        with self.assertRaises(CheckError):
            cd.freshness(TARGETS, samples()[1:], 60)

    def test_probe_uses_management_get_only(self):
        hosts = {name: "10.0.0." + str(i) for i, name in enumerate(kc.ROLES, 1)}
        calls = []

        class Connection:
            def __init__(self, host, port, timeout):
                self.host, self.port = host, port

            def request(self, method, path):
                calls.append((self.host, self.port, method, path))
                self.path = path

            def getresponse(self):
                result = {"status": "ready"} if self.path == "/readyz" else {"in_flight": 0, "accepted": 1}
                stream = io.BytesIO(rr.encode(result))
                stream.status = 200
                return stream

            def close(self):
                pass

        out = io.StringIO()
        with patch("http.client.HTTPConnection", Connection), redirect_stdout(out), \
                patch("sys.stdin", io.StringIO(json.dumps(hosts))):
            exec(kc.PROBE, {})
        self.assertEqual(cd.activity(json.loads(out.getvalue())), dict.fromkeys(kc.ROLES, 1))
        self.assertCountEqual(calls, [(host, 9090, "GET", path) for host in hosts.values()
                                      for path in ("/readyz", "/activity")])

    def test_busy_or_missing_handler(self):
        rows = {name: {"in_flight": 1, "accepted": 1} for name in kc.ROLES}
        for values in (rows, {}):
            with self.assertRaises(CheckError):
                cd.activity(values)

    def test_late_traffic_restarts_drain(self):
        clock, saved = Clock(), {}
        with patch.object(kc, "inventory_check"), patch.object(kc, "probe", side_effect=[
                {"count": 1}, CheckError("busy"), {"count": 2}, {"count": 3}, {"count": 3}]):
            self.assertEqual(kc.drain(Mock(), {}, clock, saved.__setitem__, "drain"), {"count": 3})
        self.assertEqual(clock.tick(), 20_000)
        self.assertIn("error", saved["drain-002"])

    def test_active_job_prevents_maintenance(self):
        store = Mock()
        store.lab.kube.return_value = json.dumps({"items": [{"metadata": {"name": "active"}}]})
        with self.assertRaises(CheckError):
            kc.inventory_check(store, {})
        store.objects.assert_not_called()

    def test_no_implicit_restore(self):
        with self.assertRaises(CheckError):
            kc.recover_under_lock(Mock(), RUN, HEAD, HEAD, confirm="", launch=Mock())


if __name__ == "__main__":
    unittest.main()
