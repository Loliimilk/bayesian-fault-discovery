"""Exercise the admission gate against an idle store and isolated defects."""
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "apps/store")]
import bootstrap_kind as bk
import check_platform
import check_readiness as gate
import kind_probe
from test_kind_databases import reports
from test_kind_store import REV, UID, find, objects
from test_telemetry import samples
from trial_store import baseline


ENGINE = "40 0 10 50 0 0 0 0 4194304 6291456 2097152 200 200 0 0"
COUNTERS = ENGINE + "\n123456\nmax\nhigh 0\noom 0\noom_kill 0"


def stamp(seconds):
    return datetime.fromtimestamp(time.time() - seconds, timezone.utc).isoformat()


def mark_stable(pod):
    ready = pod["status"]["conditions"][0]
    ready["lastTransitionTime"] = stamp(180)
    state, = pod["status"]["containerStatuses"]
    state["state"] = {"running": {"startedAt": stamp(200)}}


class AdmissionTests(unittest.TestCase):
    def setUp(self):
        self.items = objects()
        for obj in self.items:
            if obj["kind"] == "Pod":
                mark_stable(obj)
            if obj["kind"] in ("Deployment", "StatefulSet"):
                obj["metadata"]["generation"] = 1
                obj["status"].update(observedGeneration=1, replicas=1, updatedReplicas=1)
            if obj["kind"] == "StatefulSet":
                obj["status"].update(currentRevision="v1", updateRevision="v1")
        self.node = {"metadata": {"name": bk.NODE, "uid": "stable-node"},
                     "status": {"conditions": [{"type": "Ready", "status": "True"}] + [
                         {"type": k, "status": "False"} for k in ("MemoryPressure", "DiskPressure", "PIDPressure")],
                         "nodeInfo": {"kubeletVersion": "v1.37.0", "operatingSystem": "linux",
                                      "architecture": "amd64"}}}
        self.monitor = deepcopy(find(self.items, "Pod", "gateway-abc"))
        self.monitor["metadata"].update(name=gate.NAME, uid="monitor")
        self.counters = COUNTERS
        self.jobs, self.crds, self.faults, self.traffic = [], [], [], []
        self.free, self.offset = 4194304, {}
        self.db = reports()
        self.expected, _ = baseline()
        self.lab = Mock(versions=bk.pins())
        self.lab.kube.side_effect = self.kube
        self.lab.docker.side_effect = self.docker
        self.store = Mock(lab=self.lab, uid=UID, revision=REV)
        self.store.objects.return_value = self.items
        self.store.run_in.side_effect = self.run_in
        self.mock("builtins.print")
        self.mock("check_readiness.identity", return_value={"Pod": "monitor", "restarts": 0})
        self.mock("check_readiness.node_inputs", return_value=("192.0.2.1", "preview"))
        self.mock("check_readiness.forward", return_value=nullcontext("loopback"))
        self.mock("check_readiness.query", side_effect=self.query)
        self.rows = samples()

    def mock(self, name, **kwargs):
        p = patch(name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def kube(self, verb, *args):
        if verb == "exec":
            self.assertEqual(args[-5:], ("postgres", "--", "df", "-Pk", "/var/lib/postgresql/data"))
            return f"device 6000000 1000 {self.free} 1% /"
        self.assertEqual(verb, "get")
        if args[0] == "node":
            return json.dumps(self.node)
        if args[0] == "pod":
            return json.dumps(self.monitor)
        return json.dumps({"items": {"jobs": self.jobs, "crds": self.crds,
                                     "networkchaos.chaos-mesh.org": self.faults}[args[0]]})

    def docker(self, *args):
        self.assertEqual(args[:2], ("exec", bk.NODE))
        return self.counters if args[2] == "sh" else str(time.time())

    def run_in(self, targets, name, *args, stdin=None):
        self.assertEqual(args[0], "-c")
        if stdin is None:
            self.assertEqual(args[1], "import time; print(time.time())")
            return str(time.time() + self.offset.get(name, 0)).encode()
        self.assertEqual(args[-1], "--baseline")
        self.assertEqual(json.loads(stdin), self.expected[name])
        return json.dumps({**self.db[name], "epoch": time.time() + self.offset.get(name + "-db", 0)}).encode()

    def query(self, binding, expression, end, result_type):
        if expression == "time()":
            return [0, str(time.time() + self.offset.get("Prometheus", 0))]
        if expression != gate.RAW:
            self.assertEqual(expression, gate.HTTP + "[60s]")
            return [{"metric": {"service": "gateway", "pod_uid": "pod-gateway"},
                     "values": [[end - 55 + i * 5, str(v)] for i, v in enumerate(self.traffic)]}
                    ] if self.traffic else []
        rows = deepcopy(self.rows)
        for row in rows:
            labels = row["metric"]
            if "pod" in labels:
                name = labels["pod"].removesuffix("-pod")
                labels["pod"] = name + ("-abc" if name in gate.ROLES else "-0")
                if "pod_uid" in labels:
                    labels["pod_uid"] = "pod-" + name
            for sample in row["values"]:
                sample[0] += end - 60
        return rows

    def test_idle_lab_and_completed_job_are_accepted_without_writes(self):
        self.jobs.append({"metadata": {"name": "done"}, "status": {
            "conditions": [{"type": "Complete", "status": "True"}]}})
        self.crds.append({"metadata": {"name": "networkchaos.chaos-mesh.org"}})
        original = deepcopy(self.items)
        gate.verify_store(self.store)
        self.assertEqual(self.items, original)
        self.assertEqual(self.store.run_in.call_count, 11)
        self.assertEqual(self.store.objects.call_count, 2)
        self.assertEqual({call[0] for call in self.store.method_calls},
                         {"objects", "guard", "run_in", "lab.docker", "lab.kube"})

    def test_missing_controller_or_unbound_volume(self):
        with self.subTest("claim"):
            pvc = find(self.items, "PersistentVolumeClaim", "data-order-db-0")
            pvc["status"]["phase"] = "Pending"
            with self.assertRaisesRegex(bk.CheckError, "storage"):
                gate.snapshot(self.store)
            pvc["status"]["phase"] = "Bound"
        self.items.remove(find(self.items, "Deployment", "payment"))
        with self.assertRaisesRegex(bk.CheckError, "Deployment"):
            gate.snapshot(self.store)

    def test_ready_pod_does_not_hide_unfinished_rollout(self):
        dep = find(self.items, "Deployment", "order")
        dep["metadata"]["generation"] += 1
        with self.assertRaisesRegex(bk.CheckError, "order: rollout"):
            gate.verify_store(self.store)
        dep["status"]["observedGeneration"] += 1
        find(self.items, "StatefulSet", "order-db")["status"]["updateRevision"] = "v2"
        with self.assertRaisesRegex(bk.CheckError, "pending database revision"):
            gate.verify_store(self.store)
        self.store.run_in.assert_not_called()

    def test_unstable_or_oom_killed_pod(self):
        pod = find(self.items, "Pod", "payment-db-0")
        runtime = pod["status"]["containerStatuses"][0]
        runtime["lastState"] = {"terminated": {"reason": "OOMKilled"}}
        with self.assertRaisesRegex(bk.CheckError, "payment-db-0: OOMKilled"):
            gate.verify_store(self.store)
        runtime.pop("lastState")
        runtime["state"]["running"]["startedAt"] = stamp(5)
        with self.assertRaisesRegex(bk.CheckError, "stable"):
            gate.verify_store(self.store)
        self.store.run_in.assert_not_called()

    def test_changed_identities_or_restart(self):
        before = gate.snapshot(self.store)
        for field, value, reason in [("uid", "replacement", "UID"), ("restarts", 1, "restart"),
                                     ("image_id", "other", "image")]:
            after = deepcopy(before)
            after["targets"]["order"][field] = value
            with self.assertRaisesRegex(bk.CheckError, reason):
                gate.compare(before, after)
        for field in ("objects", "bindings", "monitor"):
            after = deepcopy(before)
            after[field].clear()
            with self.assertRaisesRegex(bk.CheckError, field):
                gate.compare(before, after)

    def test_clock_offset(self):
        for name in ("payment", "order-db", "Prometheus"):
            self.offset = {name: -7}
            with self.assertRaisesRegex(bk.CheckError, name + " clock bound"):
                gate.verify_store(self.store)

    def test_empty_seed_and_dirty_journals(self):
        for owner, table, count in (("catalog", "products", 0), ("order", "orders", 1),
                                    ("payment", "authorizations", 1)):
            self.db = reports()
            self.db[owner]["rows"][table] = count
            with self.assertRaisesRegex(bk.CheckError, owner + "-db: wrong initial"):
                gate.verify_store(self.store)
        self.db = reports()
        self.db["inventory"]["versions"] = self.db["pricing"]["versions"]
        with self.assertRaisesRegex(bk.CheckError, "migration identity"):
            gate.verify_store(self.store)

    def test_conflicting_jobs_or_chaos(self):
        for status in ({}, {"active": 1}, {"conditions": [{"type": "Complete", "status": "False"}]}):
            self.jobs = [{"metadata": {"name": "load"}, "status": status}]
            with self.assertRaisesRegex(bk.CheckError, "Job: load"):
                gate.verify_store(self.store)
        self.jobs = []
        self.crds = [{"metadata": {"name": "networkchaos.chaos-mesh.org"}}]
        self.faults = [{}]
        with self.assertRaisesRegex(bk.CheckError, "active experiment"):
            gate.verify_store(self.store)
        self.store.run_in.assert_not_called()

    def test_pressure_flags_and_counters(self):
        for condition in self.node["status"]["conditions"][1:]:
            condition["status"] = "Unknown"
            with self.assertRaisesRegex(bk.CheckError, condition["type"]):
                gate.verify_store(self.store)
            condition["status"] = "False"
        for old, new, error in [("oom_kill 0", "oom_kill 1", "OOM"), ("max", "1048576", "memory"),
                                ("2097152", "1024000", "memory"), ("4194304", "512", "filesystem")]:
            self.counters = COUNTERS.replace(old, new)
            with self.assertRaisesRegex(bk.CheckError, error):
                gate.verify_store(self.store)
        self.counters = COUNTERS
        self.free = 1024
        with self.assertRaisesRegex(bk.CheckError, "backing filesystem"):
            gate.verify_store(self.store)

    def test_swap_or_high_event_during_check(self):
        before = gate.snapshot(self.store)
        for field in ("swap_out_pages", "swap_in_pages", "memory_high_events"):
            after = deepcopy(before)
            after["engine"][field] += 1
            with self.assertRaisesRegex(bk.CheckError, field):
                gate.compare(before, after)

    def test_recent_traffic(self):
        self.traffic = [1] * 12
        gate.verify_store(self.store)
        for recent in ([1] * 11 + [2], [1] * 11):
            self.traffic = recent
            with self.assertRaisesRegex(bk.CheckError, "recent traffic"):
                gate.verify_store(self.store)

    def test_stale_data(self):
        self.rows[-1]["values"] = self.rows[-1]["values"][:2]
        with self.assertRaisesRegex(bk.CheckError, "stale timestamps"):
            gate.verify_store(self.store)

    def test_cli_lock_and_no_bootstrap(self):
        with patch.object(gate, "locked_lab", return_value=nullcontext(self.lab)) as lock, \
                patch.object(gate, "clean_revision", return_value=REV), \
                patch.object(gate, "Store", return_value=self.store), \
                patch.object(sys, "argv", ["check_platform.py", "ready", "--context", "default"]):
            self.assertEqual(check_platform.main(), 0)
            lock.assert_called_once_with("default", check_resources=True, existing_only=True)
            self.lab.run.assert_called_once_with("status")
            lock.side_effect = bk.CheckError("Another lab operation is active")
            self.assertEqual(check_platform.main(), 1)


class ReadOnlyTests(unittest.TestCase):
    def test_missing_state_is_not_created(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(bk, "STATE", Path(tmp) / "missing"), \
                patch.dict(sys.modules, {"fcntl": Mock()}), patch.object(bk, "architecture"), \
                patch.object(bk, "verify"), patch.object(bk, "check_engine"), patch.object(bk.os, "umask"):
            with self.assertRaisesRegex(bk.CheckError, "Missing or linked lock"):
                with bk.locked_lab("default", check_resources=False, existing_only=True):
                    self.fail("Entered an unowned lab")
            self.assertFalse(bk.STATE.exists())

    def test_sql_uses_read_only_transaction_and_catches_equal_count_drift(self):
        db = MagicMock()
        db.info.server_version = 160000
        connection = MagicMock()
        connection.__enter__.return_value = db
        sql = Mock()
        sql.SQL.return_value.format.return_value = "SELECT rows"
        expected = {"prices": [{"price": 5100}]}
        rows = [({"price": 5100},)]

        def execute(query, params=None):
            cursor = Mock()
            if "pg_has_role" in query:
                cursor.fetchone.return_value = (False,)
            if "pg_tables" in query:
                cursor.fetchall.return_value = [("prices", "pricing_owner"), ("schema_migrations", "pricing_owner")]
            if query == "SELECT rows":
                self.assertEqual(params, (2,))
                return rows
            if "SELECT version" in query:
                cursor.fetchall.return_value = [(1, "a"), (2, "b")]
            if "clock_timestamp" in query:
                cursor.fetchone.return_value = (time.time(),)
            return cursor

        db.execute.side_effect = execute
        with patch.dict(sys.modules, {"database": SimpleNamespace(connect=Mock(return_value=connection)),
                                      "psycopg": SimpleNamespace(sql=sql)}), \
                patch.dict("os.environ", {"PGHOST": "pricing-db"}):
            result = kind_probe.baseline_check("pricing", expected)
            self.assertEqual(result["rows"], {"prices": 1})
            self.assertIn("READ ONLY", db.execute.call_args_list[0].args[0])
            self.assertTrue(all(c.args[0].strip().startswith(("SELECT", "SET")) for c in db.execute.call_args_list))
            rows[0] = ({"price": 5101},)
            with self.assertRaisesRegex(ValueError, "initial rows"):
                kind_probe.baseline_check("pricing", expected)


if __name__ == "__main__":
    unittest.main()
