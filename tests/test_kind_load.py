"""Exercise control admission, Job construction and stream counts offline."""
from contextlib import nullcontext, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import kind_load as load
import record_run as rr
from check_load import inspect


def control():
    return rr.plan(str(uuid4()), rr.utc(), dict(commit="a"*40, tree="b"*40, dirty=False), "3.12.0", 42, [0]*11)


class LoadTests(unittest.TestCase):
    def setUp(self):
        self.plan = control()
        self.run_id = self.plan["run_id"]
        self.script = (ROOT / "load/store.js").read_bytes()
        self.docs = load.manifests(self.plan, self.script)

    def test_isolated_single_job(self):
        namespace, config, claim, job = self.docs
        self.assertEqual(namespace["metadata"]["name"], "bfd-load-" + self.run_id)
        for obj in (config, claim, job):
            self.assertEqual(obj["metadata"]["namespace"], namespace["metadata"]["name"])
        self.assertTrue(config["immutable"])
        self.assertEqual(config["data"]["store.js"].encode(), self.script)
        self.assertEqual(json.loads(config["data"]["run.json"]), self.plan)
        spec = job["spec"]
        self.assertEqual((spec["parallelism"], spec["completions"], spec["backoffLimit"]), (1, 1, 0))
        pod = spec["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertEqual(pod["restartPolicy"], "Never")
        container, = pod["containers"]
        self.assertRegex(container["image"], r"^grafana/k6:2\.4\.0@sha256:[a-f0-9]{64}$")
        self.assertEqual(container["workingDir"], "/results")
        self.assertIn("--out=json=$(CAPTURE_ID).metrics.jsonl", container["args"])
        self.assertIn("--console-output=$(CAPTURE_ID).events.jsonl", container["args"])
        self.assertEqual(pod["volumes"][1]["persistentVolumeClaim"]["claimName"], claim["metadata"]["name"])
        self.assertNotIn("FIXTURE_PORT", json.dumps(pod))
        self.assertNotIn("suspend", spec)

    def test_schedule(self):
        generator = self.plan["generator"]
        self.assertEqual(generator["sha256"], rr.INPUTS["load/store.js"])
        self.assertEqual(generator["executor"], "constant-arrival-rate")
        for stream in self.plan["streams"]:
            self.assertEqual((stream["starts_per_second"], stream["duration_s"], stream["timeout_ms"]), (8, 90, 5000))
            self.assertGreater(generator["preallocated_vus"], 40)
            self.assertGreater(generator["graceful_stop_s"], 5)

    def test_reject_fault_and_script_drift(self):
        with self.assertRaises(load.CheckError):
            load.manifests(self.plan, self.script + b" ")
        self.plan["delays_ms"][2] = 150
        with self.assertRaises(load.CheckError):
            load.manifests(self.plan, self.script)

    def test_preview_is_suspended(self):
        output = io.StringIO()
        with patch.object(load, "render", return_value=(self.plan, None, None, self.docs)), \
                patch.object(sys, "argv", ["load", "plan", self.run_id]), redirect_stdout(output):
            self.assertEqual(load.main(), 0)
        self.assertTrue(json.loads(output.getvalue())[-1]["spec"]["suspend"])

    def start_patch(self, replacement):
        value = replacement.start()
        self.addCleanup(replacement.stop)
        return value

    def mock_lab(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve() / "runs/load" / self.run_id
        lab = Mock(kubectl=["kubectl"])
        lab.run.return_value = "store-uid"
        self.start_patch(patch.object(rr, "ROOT", Path(tmp.name).resolve()))
        self.start_patch(patch.object(load, "locked_lab", return_value=nullcontext(lab)))
        self.start_patch(patch.object(load, "Store"))
        self.ready = self.start_patch(patch.object(load, "verify_store"))
        self.ready.return_value = dict.fromkeys(("node", "engine", "targets", "bindings", "monitor"), {})
        self.collect = self.start_patch(patch.object(load.load_evidence, "collect"))
        self.verify = self.start_patch(patch.object(rr, "verify"))
        self.source = self.start_patch(patch.object(rr, "source", return_value=self.plan["source"]))
        self.render = self.start_patch(patch.object(load, "render",
                                        return_value=(self.plan, {"passed": True}, "head", self.docs)))
        self.create = self.start_patch(patch.object(load.subprocess, "run"))

    def test_admission_fails_closed(self):
        self.mock_lab()
        for receipt in (None, {"passed": False}, {"passed": True}):
            self.render.return_value = (self.plan, receipt, "head", self.docs)
            self.source.return_value = {} if receipt and receipt["passed"] else self.plan["source"]
            with self.assertRaises(load.CheckError):
                load.submit(self.run_id, "default")
        self.source.return_value = self.plan["source"]
        self.ready.side_effect = load.CheckError("unhealthy")
        with self.assertRaises(load.CheckError):
            load.submit(self.run_id, "default")
        self.assertFalse(self.folder.exists())
        self.create.assert_not_called()

    def test_intent_precedes_creation(self):
        self.mock_lab()
        def create(args, **kwargs):
            self.assertIn("create", args)
            self.assertTrue((self.folder / "intent.json").is_file())
            obj = json.loads(kwargs["input"])
            return Mock(returncode=0, stdout=rr.encode({"metadata": {**obj["metadata"], "uid": str(uuid4())}}))
        self.create.side_effect = create
        with redirect_stdout(io.StringIO()):
            load.submit(self.run_id, "default")
        self.verify.assert_called_once_with(self.run_id, "head")
        self.ready.assert_called_once()
        self.collect.assert_called_once_with(load.Store.return_value, self.ready.return_value,
                                             self.plan, "head", self.docs, self.folder)
        self.assertEqual(self.create.call_count, 4)
        self.assertTrue((self.folder / "Job.json").is_file())

    def test_no_retry_after_ambiguous_creation(self):
        self.mock_lab()
        self.create.return_value = Mock(returncode=1)
        with self.assertRaises(load.CheckError):
            load.submit(self.run_id, "default")
        with self.assertRaises(FileExistsError):
            load.submit(self.run_id, "default")
        self.create.assert_called_once()
        self.collect.assert_not_called()


class AccountingTests(unittest.TestCase):
    def setUp(self):
        self.plan = control()
        self.identity = dict(run_id=self.plan["run_id"], capture_id=str(uuid4()))
        self.summary = dict(**self.identity, version=1, manifest_sha256=self.plan["manifest_sha256"], streams={})
        self.events = [dict(**self.identity, type="setup", ms=0, manifest_sha256=self.plan["manifest_sha256"])]
        self.points = []
        for op in ("browse", "checkout"):
            totals = dict(client_start=720, client_terminal=720, http_reqs=720, iterations=721,
                          boundary_calls=1, dropped_iterations=0)
            self.summary["streams"][op] = dict(planned=720, **totals)
            for name, value in totals.items():
                if value:
                    self.point(op, name, value)
            for i in range(720):
                keys = dict(**self.identity, operation=op, iteration=i, vu_id=1 + i % 48, origin_ms=0)
                self.events.append(dict(**keys, type="start", setup_ms=0, ms=i*125))
                elapsed = 5000 if op == "browse" else 1
                self.events.append(dict(**keys, type="terminal", start_ms=i*125, ms=i*125+elapsed, elapsed_ms=elapsed))
            self.events.append(dict(**self.identity, type="boundary", operation=op, iteration=720, ms=90000, origin_ms=0))
        self.events.append(dict(**self.identity, type="teardown", setup_ms=0, ms=95000))

    def point(self, op, name, value):
        self.points.append(dict(type="Point", metric=name, data=dict(value=value, tags=dict(**self.identity, scenario=op))))

    def report(self):
        return inspect(self.plan, self.summary, self.events, self.points)

    def test_boundary_and_grace(self):
        report = self.report()
        for op in report.values():
            self.assertTrue(op["complete"])
            self.assertEqual([op[k] for k in ("before_window", "in_window", "after_window")], [160, 320, 240])
        self.assertEqual(report["browse"]["drained"], 40)
        self.assertEqual(report["checkout"]["drained"], 0)

    def test_drop_survives_successful_exit(self):
        self.point("checkout", "dropped_iterations", 1)
        self.summary["streams"]["checkout"]["dropped_iterations"] = 1
        self.assertFalse(self.report()["checkout"]["complete"])

    def test_reject_damaged_captures(self):
        original = self.events
        for broken in (original[:-1], original[:2]+original[3:], original[:2]+original[1:],
                       [original[0], dict(original[1], capture_id="wrong"), *original[2:]]):
            self.events = broken
            with self.assertRaises(ValueError):
                self.report()
        self.events = original
        self.points[0]["data"]["value"] -= 1
        with self.assertRaises(ValueError):
            self.report()


if __name__ == "__main__":
    unittest.main()
