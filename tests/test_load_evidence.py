"""Exercise observation, export and offline replay without contacting a cluster."""
from contextlib import nullcontext
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "apps/optimizer/tests")]
import kind_load
import load_evidence as evidence
import load_export as export
import load_observer as observer
import record_run as rr
from bootstrap_kind import NODE, CheckError
from fault_discovery.client_context import _span
from test_client_capture import RUN, POD, SETUP, IDENTITY, stream


SCRIPT = (ROOT / "load/store.js").read_bytes()


def fixture():
    plan = rr.plan(RUN, rr.utc(), dict(commit="a"*40, tree="b"*40, dirty=False), "3.12.0", 42, [0]*11)
    docs = kind_load.manifests(plan, SCRIPT)
    resources = {doc["kind"]: "uid-" + doc["kind"] for doc in docs}
    targets = {name: {"uid": "pod-" + name, "name": name, "restarts": 0} for name in plan["target_order"]}
    generator = dict(uid=POD, job_uid=resources["Job"], image=plan["configured"]["k6_image"],
                     image_id="image", container_id="container", node=NODE, exit_code=0)
    samples = [dict(before_ms=SETUP+t, after_ms=SETUP+t+100, monotonic_ms=t, clock_bound_ms=50,
                    local_time_ms=SETUP+t+100, node_time_ms=SETUP+t+50,
                    generator_count=1, generator_uid=POD, node=NODE, chaos_absent=True,
                    target_uids={name: row["uid"] for name, row in targets.items()})
               for t in range(0, 70_001, 5000)]
    context = dict(run_id=RUN, manifest_sha256=plan["manifest_sha256"], snapshot_sha256=plan["snapshot_sha256"],
                   script_sha256=sha256(SCRIPT).hexdigest(), before=targets, after=deepcopy(targets),
                   resources=resources, namespace_uid="store", node_uid="node", monitor_uid="prom",
                   bindings_before={}, bindings_after={}, generator=generator, node=NODE,
                   job_uid=resources["Job"], samples=samples)
    return plan, docs, context


def capture(plan, late):
    b = stream("browse")
    c = stream("checkout", outcomes={i: (0, 1050, True, 5000) for i in range(160, 164)} if late else {})
    setup = dict(**IDENTITY, type="setup", ms=SETUP, manifest_sha256=plan["manifest_sha256"])
    end = dict(**IDENTITY, type="teardown", setup_ms=SETUP, ms=SETUP+95_000)
    summary = dict(**IDENTITY, version=1, manifest_sha256=plan["manifest_sha256"],
                   streams=dict(browse=b[2], checkout=c[2]))
    return {"events.jsonl": ("\n".join([json.dumps(setup), *b[0], *c[0], json.dumps(end)])+"\n").encode(),
            "metrics.jsonl": ("\n".join(b[1]+c[1])+"\n").encode(), "summary.json": rr.encode(summary)}


class ObservationTests(unittest.TestCase):
    def setUp(self):
        self.plan, self.docs, self.ctx = fixture()

    def test_clock_uncertainty_shrinks_both_ends(self):
        span = _span(self.plan, self.ctx, SCRIPT)
        self.assertEqual((span.first_ms, span.through_ms, span.fault), (SETUP+150, SETUP+69_950, False))

    def test_reject_gap_clock_jump_concurrent_load_and_chaos(self):
        for change in (dict(clock_bound_ms=5001), dict(monotonic_ms=30010), dict(generator_count=2),
                       dict(chaos_absent=False), dict(target_uids={}), dict(generator_uid="other"),
                       dict(after_ms=SETUP+34_001)):
            ctx = deepcopy(self.ctx)
            ctx["samples"][6].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                _span(self.plan, ctx, SCRIPT)
        del self.ctx["samples"][5]
        with self.assertRaises(ValueError):
            _span(self.plan, self.ctx, SCRIPT)

    def test_reject_script_and_storage_drift(self):
        with self.assertRaises(ValueError):
            _span(self.plan, self.ctx, SCRIPT+b" ")
        self.ctx["bindings_after"]["order"] = "new-volume"
        with self.assertRaises(ValueError):
            _span(self.plan, self.ctx, SCRIPT)

    def test_generator_owner_runtime_and_arguments(self):
        job = self.docs[-1]
        pod = deepcopy(job["spec"]["template"])
        pod["metadata"].update(uid=POD, namespace=job["metadata"]["namespace"],
                               ownerReferences=[dict(controller=True, kind="Job", uid="job")])
        pod["spec"]["nodeName"] = NODE
        state = dict(name="k6", ready=True, restartCount=0, state={"running": {}}, imageID="image", containerID="id")
        pod["status"] = dict(phase="Running", containerStatuses=[state])
        self.assertEqual(observer._generator(pod, job, "job")["uid"], POD)
        self.assertTrue(observer._other_load(pod))
        with self.assertRaises(CheckError):
            observer._generator(pod, job, "other")
        state["restartCount"] = 1
        with self.assertRaises(CheckError):
            observer._generator(pod, job, "job")
        state["restartCount"] = 0
        pod["spec"]["containers"][0]["args"].append("--vus=1")
        with self.assertRaises(CheckError):
            observer._generator(pod, job, "job")

    def test_monitoring_gaps_are_explicit(self):
        lab = Mock()
        monitor = dict(Pod="prom", container="monitor", restarts=0)
        state = dict(ready=True, containerID="monitor", restartCount=0)
        lab.kube.return_value = json.dumps({"metadata": {"uid": "prom"}, "status": {"containerStatuses": [state]}})
        before = {"targets": self.ctx["before"], "monitor": monitor}
        with patch.object(evidence, "forward", return_value=nullcontext("localhost")), \
                patch.object(evidence, "clock"), patch.object(evidence.telemetry, "query", return_value=[]):
            report = evidence._metrics(lab, before, 65)
        self.assertEqual(report["range_seconds"], 60)
        self.assertTrue(any("missing" in issue for issue in report["problems"]))
        self.assertIn("empty p99", report["problems"])

    def test_unsettled_or_changing_journals(self):
        store = Mock()
        order = rr.encode(dict(owner="order", digest="a"*64, counts=dict(confirmed=1, failed=0, pending=0, checking=0)))
        payment = rr.encode(dict(owner="payment", digest="a"*64, counts=dict(authorized=1)))
        store.run_in.side_effect = [order, payment, order, payment.replace(b"a"*64, b"b"*64)]
        report = evidence._audit_journals(store, self.ctx["after"])
        self.assertEqual(report["reasons"], ["journals_changed"])
        self.assertTrue(all(call.args[-1] == "journal_audit.py" for call in store.run_in.call_args_list))


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        self.plan, self.docs, self.ctx = fixture()
        self.uids = self.ctx["resources"]
        self.initial = dict(node="node", engine={}, targets=self.ctx["before"], bindings={}, monitor={"Pod": "prom"})
        self.save("intent", dict(run_id=RUN, readiness_sha256="head", namespace_uid="store",
                                 namespace=self.docs[0]["metadata"]["name"], resources_sha256=rr.digest(self.docs)))
        self.save("initial", self.initial)
        for doc in self.docs:
            self.save(doc["kind"], dict(name=doc["metadata"]["name"], uid=self.uids[doc["kind"]]))
        for i, sample in enumerate(self.ctx["samples"]):
            self.save(f"sample-{i:03d}", sample)

    def save(self, name, obj):
        rr.publish(self.folder / (name + ".json"), rr.encode(obj))

    def copy(self, files, corrupt=None):
        lab = Mock()
        reader = export.reader(self.plan)
        reader["metadata"]["uid"] = "reader"
        reader["spec"]["nodeName"] = NODE
        reader["status"] = {"phase": "Running"}
        lab.kube.return_value = json.dumps(reader)
        commands = []

        def execute(lab, args, data=None):
            commands.append(args[0])
            if args[0] == "create":
                spec = json.loads(data)["spec"]
                self.assertTrue(spec["volumes"][0]["persistentVolumeClaim"]["readOnly"])
                self.assertTrue(spec["containers"][0]["volumeMounts"][0]["readOnly"])
                self.assertFalse(spec["automountServiceAccountToken"])
                return rr.encode(reader)
            suffix = args[-1].removeprefix(POD + ".")
            raw = files[suffix]
            return sha256(raw).hexdigest().encode() + b"\n" + (raw[:-1] if suffix == corrupt else raw)

        with patch.object(export, "_check_claim"), patch.object(export, "_kubectl", side_effect=execute):
            try:
                return export.copy_capture(lab, self.plan, self.uids, POD, self.folder)
            finally:
                self.assertNotIn("delete", commands)

    def seal(self, late=False, damaged=False, confirmed=720):
        files = capture(self.plan, late)
        if damaged:
            files["events.jsonl"] = files["events.jsonl"].replace(b'"type": "terminal"', b'"type": "start"', 1)
        copied = self.copy(files)
        metrics = {"problems": ["missing resource sample"], "traffic": {"p99": [0.01]}}
        journals = {"settled": True, "order": {"counts": {"confirmed": confirmed}}}
        return evidence.seal(self.folder, self.plan, "head", self.docs, self.ctx, copied, metrics, journals)

    def test_collection_from_live_samples_to_offline_result(self):
        # The clock and API responses stand in for Kind. Use the actual
        # observer, exporter, scorer, archive writer and verifier.
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp).resolve()
            for name in ("initial", "intent", *self.uids):
                rr.publish(folder / (name + ".json"), (self.folder / (name + ".json")).read_bytes())
            self.folder = folder
            self.exercise_collection()

    def exercise_collection(self):
        store = Mock(uid="store")
        store.objects.return_value = []
        lab = store.lab
        job = self.docs[-1]
        pod = deepcopy(job["spec"]["template"])
        pod["metadata"].update(uid=POD, namespace=job["metadata"]["namespace"],
                               ownerReferences=[dict(controller=True, kind="Job", uid=self.uids["Job"])])
        pod["spec"]["nodeName"] = NODE
        state = dict(name="k6", ready=True, restartCount=0, state={"running": {}}, imageID="image", containerID="id")
        pod["status"] = dict(phase="Running", containerStatuses=[state])
        timer = Mock()
        timer.monotonic.return_value = 0

        def advance(seconds):
            timer.monotonic.return_value += seconds

        timer.sleep.side_effect = advance
        timer.time_ns.side_effect = lambda: int((SETUP + 1000 * timer.monotonic()) * 1_000_000)
        lab.docker.side_effect = lambda *args: str(timer.time_ns() // 1_000_000)

        def get(action, kind, *args):
            self.assertEqual(action, "get")
            if kind == "configmap":
                return json.dumps({**self.docs[1], "metadata": {"uid": self.uids["ConfigMap"]}})
            if kind == "pods":
                if timer.monotonic() >= 95:
                    state["state"] = {"terminated": {"exitCode": 0}}
                    pod["status"]["phase"] = "Succeeded"
                return json.dumps({"items": [pod]})
            if kind == "job":
                return json.dumps({"metadata": {"uid": self.uids["Job"]}, "status": {
                    "succeeded": 1, "conditions": [{"type": "Complete", "status": "True"}]}})
            if kind == "node":
                return json.dumps({"metadata": {"uid": "node"}})
            if kind == "crds":
                return '{"items":[]}'
            self.fail(kind)

        lab.kube.side_effect = get
        targets = self.initial["targets"]
        ids = {k: v["uid"] for k, v in targets.items()}
        files = capture(self.plan, True)
        journals = {"settled": True, "order": {"counts": {"confirmed": 720}}}
        with patch.object(observer, "time", timer), patch.object(observer, "_targets", return_value=ids), \
                patch.object(evidence, "inventory", return_value=targets), patch.object(evidence, "topology", return_value={}), \
                patch.object(evidence, "copy_capture", side_effect=lambda *args: self.copy(files)), \
                patch.object(evidence, "_audit_journals", return_value=journals), \
                patch.object(evidence, "_metrics", return_value={"problems": []}) as metrics, \
                patch.object(rr, "verify") as verify:
            result = evidence.collect(store, self.initial, self.plan, "head", self.docs, self.folder)
            verify.assert_called_once_with(RUN, "head")
            metrics.assert_called_once_with(lab, self.initial, (SETUP + 65_000) / 1000)
        self.assertEqual(len(list(self.folder.glob("sample-*.json"))), 19)
        self.assertEqual(result["score"]["D"], 0.25)
        self.assertEqual(result, evidence.verify(self.folder, self.plan, "head", self.docs, result["archive_sha256"]))

    def test_replay_both_scores_and_reject_tampering(self):
        result = self.seal()
        self.assertEqual(result["score"]["D"], -0.96)
        self.assertEqual(result["telemetry_problems"], ["missing resource sample"])
        digest = result["archive_sha256"]
        self.assertEqual(result, evidence.verify(self.folder, self.plan, "head", self.docs, digest))
        with self.assertRaises(CheckError):
            evidence.verify(self.folder, self.plan, "head", self.docs, "0"*64)
        for name in ("score.json", "sample-001.json", POD + ".events.jsonl", "metrics.json"):
            path = self.folder / name
            saved = path.read_bytes()
            path.write_bytes(saved + b" ")
            with self.assertRaises(CheckError):
                evidence.verify(self.folder, self.plan, "head", self.docs, digest)
            path.write_bytes(saved)

    def test_interrupted_export_keeps_partial_files_without_seal(self):
        with self.assertRaises(CheckError):
            self.copy(capture(self.plan, False), corrupt="metrics.jsonl")
        self.assertTrue((self.folder / (POD + ".events.jsonl")).exists())
        self.assertFalse((self.folder / "archive.json").exists())
        self.assertFalse((self.folder / (POD + ".metrics.jsonl")).exists())

    def test_server_confirmation_does_not_reverse_timeout(self):
        result = self.seal(late=True)
        self.assertTrue(result["journals"]["settled"])
        self.assertEqual(result["journals"]["client_confirmations"], 716)
        self.assertEqual(result["score"]["operations"]["checkout"]["F"], 4)
        self.assertEqual((result["score"]["K"], result["score"]["D"]), (1, 0.25))

    def test_missing_client_data_cannot_be_filled_from_server(self):
        result = self.seal(damaged=True)
        self.assertIsNone(result["score"]["D"])
        self.assertIsNone(result["score"]["K"])
        self.assertEqual(result["score"]["operations"]["checkout"]["K"], 0)

    def test_replaced_target_blocks_both_streams(self):
        self.ctx["after"]["order"]["uid"] = "changed"
        result = self.seal()
        self.assertIsNone(result["score"]["D"])
        self.assertIn("target identity", result["score"]["reason"])

    def test_missing_order_blocks_control_even_with_consistent_server_pair(self):
        result = self.seal(confirmed=719)
        self.assertFalse(result["journals"]["settled"])
        self.assertEqual(result["score"]["K"], 0)


if __name__ == "__main__":
    unittest.main()
