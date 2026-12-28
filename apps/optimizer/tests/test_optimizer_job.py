"""Job admission and export tests. No real cluster or Docker daemon required."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tools"))
from bootstrap_kind import CheckError
from fault_discovery import worker
from fault_discovery.search import ClientSearch, GPParameters
import optimizer_job as job
import run_optimizer as cli


IMAGE = "bfd-optimizer:" + "a"*40
SPACE = worker.reference()[0]


def control():
    return worker.request(None, str(uuid4()), "client-control")


class Decisions(unittest.TestCase):
    def test_reconstruct_filtered_adaptive_history(self):
        search = ClientSearch(GPParameters(SPACE), seed=13, targets=("catalog", "pricing"), budget=4)
        for i, d in enumerate((0.3, -0.5, None, 1.0)):
            data = worker.request(search, str(uuid4()), "client-bo")
            raw = worker.calculate(json.loads(worker.encode(data)), "client-bo")
            pick = search.suggest()
            self.assertEqual(worker.verify(raw, data, pick, SPACE), pick.command)
            search.observe(pick.command, d, run_id=str(i))
        with self.assertRaisesRegex(ValueError, "Budget"):
            worker.calculate(worker.request(search, str(uuid4()), "client-bo"), "client-bo")

    def test_inconsistent_history(self):
        search = ClientSearch(GPParameters(SPACE), seed=42, budget=3)
        data = worker.request(search, str(uuid4()), "client-bo")
        data["history"] = [[search.order[1].command_id, 0.1]]
        with self.assertRaisesRegex(ValueError, "History"):
            worker.calculate(data, "client-bo")

    def test_wrong_build_protocol_or_mode(self):
        for fields in (dict(build="0"*64), dict(protocol="v0"), dict(mode="client-bo"), dict(seed=0)):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                worker.calculate({**control(), **fields}, "client-control")
        with patch.object(worker, "version", return_value="0"), self.assertRaisesRegex(ValueError, "lock"):
            control()

    def test_replay_truncation_overflow_or_rewritten_digest(self):
        data = control()
        raw = worker.calculate(data, "client-control")
        self.assertEqual(worker.verify(raw, data, None, SPACE), SPACE.control)
        result = json.loads(raw)["result"]
        result["delays_ms"][0] = 50
        edited = worker.encode(dict(result=result, sha256=worker.digest(result)))
        for response, request in ((raw, control()), (raw[:-1], data), (raw+b" ", data),
                                  (raw*20, data), (edited, data)):
            with self.assertRaises(ValueError):
                worker.verify(response, request, None, SPACE)

    def test_rehashed_wrong_decision(self):
        search = ClientSearch(GPParameters(SPACE), seed=42, budget=1)
        data = worker.request(search, str(uuid4()), "client-bo")
        result = json.loads(worker.calculate(data, "client-bo"))["result"]
        result["decision"]["phase"] = "improve"
        edited = worker.encode(dict(result=result, sha256=worker.digest(result)))
        with self.assertRaises(ValueError):
            worker.verify(edited, data, search.suggest(), SPACE)


class JobTests(unittest.TestCase):
    def setUp(self):
        self.data = control()
        self.docs = job.manifests(self.data, IMAGE)
        self.ns = self.docs[0]["metadata"]["name"]
        self.spec = self.docs[-1]["spec"]["template"]["spec"]
        self.lab = Mock(kubectl=["kubectl"])
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.step = Path(tmp.name).resolve()
        self.raw = worker.calculate(self.data, "client-control")

    def test_least_privilege(self):
        ns, account, deny, config, task = self.docs
        self.assertEqual([d["kind"] for d in self.docs],
                         ["Namespace", "ServiceAccount", "NetworkPolicy", "ConfigMap", "Job"])
        self.assertEqual(ns["metadata"]["labels"]["pod-security.kubernetes.io/enforce"], "restricted")
        self.assertTrue(all(d["metadata"]["namespace"] == self.ns for d in self.docs[1:]))
        self.assertFalse(account["automountServiceAccountToken"])
        self.assertEqual(deny["spec"], dict(podSelector={}, policyTypes=["Ingress", "Egress"]))
        self.assertTrue(config["immutable"])
        self.assertEqual(json.loads(config["data"]["request.json"]), self.data)
        self.assertNotIn("ttlSecondsAfterFinished", task["spec"])
        self.assertEqual(task["spec"]["backoffLimit"], 0)
        self.assertFalse(self.spec["automountServiceAccountToken"])
        self.assertEqual(self.spec["securityContext"]["runAsUser"], 65532)
        self.assertEqual(self.spec["volumes"], [dict(name="input", configMap=dict(name="input"))])
        container, = self.spec["containers"]
        self.assertNotIn("env", container)
        self.assertEqual(container["imagePullPolicy"], "Never")
        self.assertEqual(container["securityContext"], dict(readOnlyRootFilesystem=True,
                         allowPrivilegeEscalation=False, capabilities=dict(drop=["ALL"])))

    def test_no_external_image_or_reused_namespace(self):
        with self.assertRaises(CheckError):
            job.manifests(self.data, "other:latest")
        with self.assertRaises(CheckError):
            job.manifests(dict(self.data, task_id="default"), IMAGE)

    def test_denied_create(self):
        with patch.object(job.subprocess, "run", return_value=Mock(returncode=1)) as run:
            with self.assertRaisesRegex(CheckError, "Unconfirmed"):
                job._create(self.lab, self.docs[-1])
            run.assert_called_once()
            self.assertIn("create", run.call_args.args[0])

    def collect(self, *, token=False, failed=False, owner="job", restart=0):
        self.spec.update(nodeName=job.NODE, automountServiceAccountToken=token)
        status = dict(conditions=[dict(type="Failed" if failed else "Complete", status="True")])
        meta = dict(uid="pod", ownerReferences=[dict(kind="Job", controller=True, uid=owner)])
        runtime = dict(name="optimizer", imageID="local", restartCount=restart,
                       state=dict(terminated=dict(exitCode=0, message=self.raw.decode())))
        pod = dict(metadata=meta, spec=self.spec, status=dict(phase="Succeeded", containerStatuses=[runtime]))
        self.lab.kube.side_effect = map(json.dumps, [dict(metadata=dict(uid="job"), status=status),
                                                    dict(metadata=dict(uid="ns")), dict(items=[pod])])
        return job._collect(self.lab, self.ns, dict(Job="job", Namespace="ns"), IMAGE)

    def test_identity_and_exit(self):
        self.assertEqual(self.collect(), (self.raw, "pod", "local"))
        for changes in (dict(token=True), dict(failed=True), dict(owner="other"), dict(restart=1)):
            with self.subTest(changes=changes), self.assertRaises(CheckError):
                self.collect(**changes)

    def test_interrupted_export_keeps_response(self):
        with patch.object(job.gt, "write", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            job.export(self.step, self.raw, self.data, None, SPACE, "pod", "image")
        self.assertEqual((self.step / "response.json").read_bytes(), self.raw)
        self.assertFalse((self.step / "verified.json").exists())

    def test_readback_failure_has_no_success_marker(self):
        def damaged(path, raw):
            path.write_bytes(raw[:-1])

        with patch.object(job.rr, "publish", side_effect=damaged), self.assertRaises(CheckError):
            job.export(self.step, self.raw, self.data, None, SPACE, "pod", "image")
        self.assertFalse((self.step / "verified.json").exists())

    def test_permission_error_preserves_receipts_and_never_deletes(self):
        def collect(*args):
            data = json.loads((self.step / "optimizer/intent.json").read_bytes())["request"]
            return worker.calculate(data, "client-control"), "pod", "image"

        publish = job.rr.publish

        def denied(path, raw):
            if path.name == "response.json":
                raise PermissionError
            publish(path, raw)

        with (patch.object(job, "check_idle"), patch.object(job, "build", return_value=IMAGE),
              patch.object(job.rr, "source", return_value={"commit": "a"*40}),
              patch.object(job, "_create", return_value="uid") as create,
              patch.object(job, "_collect", side_effect=collect),
              patch.object(job.rr, "publish", side_effect=denied), self.assertRaises(PermissionError)):
            job.Optimizer()(self.lab, self.step, None, "control")
        self.assertEqual(create.call_count, 5)
        self.assertTrue((self.step / "optimizer/Job.json").exists())
        self.assertFalse((self.step / "optimizer/verified.json").exists())
        self.lab.kube.assert_not_called()

    def test_export_receipt(self):
        self.assertEqual(job.export(self.step, self.raw, self.data, None, SPACE, "pod", "image"), SPACE.control)
        row = json.loads((self.step / "verified.json").read_bytes())
        self.assertEqual(row["request_sha256"], worker.digest(self.data))
        self.assertEqual(row["result_sha256"], json.loads(self.raw)["sha256"])


class Interface(unittest.TestCase):
    def test_preview_has_no_lab_effects(self):
        with patch.object(cli, "search_campaign") as campaign:
            for mode in ("client-control", "client-bo"):
                stream = io.StringIO()
                with redirect_stdout(stream):
                    args = ["--preview", "--random-seed", "42", "--" + mode]
                    self.assertEqual(cli.main(args + (["--budget", "6"] if mode == "client-bo" else [])), 0)
                docs = json.loads(stream.getvalue())["documents"]
                self.assertEqual(docs[-1]["spec"]["template"]["spec"]["containers"][0]["args"], [mode, "--job"])
            self.assertFalse(campaign.mock_calls)

    def test_explicit_mode_and_consent(self):
        for args in ([], ["--client-bo"], ["--client-control"], ["--client-control", "--budget", "1"],
                     ["--client-control", "--client-bo"], ["--client-control", "--preview", "--context", "default"]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                cli.main(["--random-seed", "42", *args])
