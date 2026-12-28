"""Exercise the full delay grid and fail-closed preview without a cluster."""
from contextlib import contextmanager, redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import plan_delay as pd
from fault_discovery.fault_space import DelayCommand, DelaySpace


RUN = "0bdb4f55-a8c0-4169-b972-1f93a94ad703"
UID = "e697340d-c0ae-435e-a043-0f559c742009"
HEAD = "b" * 64
SPACE = pd.store_space()
PAIR = DelayCommand(SPACE, (0, 0, 0, 0, 0, 150, 0, 0, 0, 0, 400))


def fixture():
    expected, pods = {}, []
    for i, name in enumerate(SPACE.target_order, 1):
        owner = name.removesuffix("-db")
        db = name != owner
        labels = {"owner": owner, "lab-uid": UID, "app.kubernetes.io/part-of": "bfd-store",
                  "app.kubernetes.io/name": name, "app.kubernetes.io/component": "database" if db else "http"}
        identity = {"name": name + ("-0" if db else "-rs-pod"), "uid": str(UUID(int=i, version=4))}
        expected[name] = identity
        pods.append({"kind": "Pod", "metadata": {**identity, "namespace": "bfd-store", "labels": labels},
                     "spec": {"nodeName": "bfd-lab-control-plane"},
                     "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]}})
    return expected, pods


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.expected, self.pods = fixture()

    def build(self, cmd=PAIR):
        return pd.build_plan(RUN, cmd, UID, self.expected, self.pods)

    def test_every_command_and_zero_control(self):
        self.assertEqual(self.build(SPACE.control)["resources"], [])
        counts = [0, 0, 0]
        ids = set()
        for cmd in SPACE.commands():
            plan = self.build(cmd)
            ids.add(plan["command_id"])
            rows = plan["resources"]
            active = [(i, ms) for i, ms in enumerate(cmd.delays_ms) if ms]
            self.assertEqual(len(rows), len(active))
            counts[len(rows)] += 1
            for row, (i, ms) in zip(rows, active):
                name, pod = SPACE.target_order[i], self.pods[i]["metadata"]
                meta, spec = row["metadata"], row["spec"]
                self.assertEqual((row["apiVersion"], row["kind"]), ("chaos-mesh.org/v1alpha1", "NetworkChaos"))
                self.assertEqual(meta["name"], f"delay-{RUN}-{name}")
                self.assertEqual(meta["namespace"], "bfd-store")
                self.assertEqual(meta["labels"], {"target": name, "lab-uid": UID, "run-id": RUN, "fault": "delay"})
                self.assertEqual(meta["annotations"]["expected-pod-uid"], pod["uid"])
                self.assertEqual(spec["selector"], {"namespaces": ["bfd-store"], "labelSelectors": pod["labels"],
                                                    "fieldSelectors": {"metadata.name": pod["name"]}})
                self.assertEqual((spec["action"], spec["direction"], spec["mode"], spec["duration"]),
                                 ("delay", "to", "one", "100s"))
                self.assertEqual(spec["delay"], {"latency": f"{ms/1000:g}s", "jitter": "0ms", "correlation": "100"})
        self.assertEqual(counts, [0, 55, 1375])
        self.assertEqual(len(ids), 1430)

    def test_missing_pod_or_second_match_even_if_terminating(self):
        other = self.pods.pop()
        with self.assertRaises(pd.CheckError):
            self.build()
        self.pods.extend([other, deepcopy(other)])
        self.pods[-1]["metadata"].update(name="other", deletionTimestamp="pending")
        with self.assertRaises(pd.CheckError):
            self.build()

    def test_wrong_owner_component_pod_or_namespace(self):
        for change in ({"owner": "order"}, {"app.kubernetes.io/component": "http"}, {"lab-uid": RUN}):
            with patch.dict(self.pods[-1]["metadata"]["labels"], change), self.assertRaises(pd.CheckError):
                self.build()
        for change in ({"name": "other"}, {"uid": RUN}, {"namespace": "kube-system"}, {"deletionTimestamp": "now"}):
            with patch.dict(self.pods[-1]["metadata"], change), self.assertRaises(pd.CheckError):
                self.build()

    def test_unready_host_network_or_wrong_node(self):
        for change in ({"hostNetwork": True}, {"nodeName": "another-node"}):
            with patch.dict(self.pods[5]["spec"], change), self.assertRaises(pd.CheckError):
                self.build()
        self.pods[5]["status"]["conditions"][0]["status"] = "False"
        with self.assertRaises(pd.CheckError):
            self.build()

    def test_refuse_shared_expected_identity_or_system_target(self):
        self.expected["payment-db"]["uid"] = self.expected["payment"]["uid"]
        with self.assertRaises(pd.CheckError):
            self.build()
        with self.assertRaises(pd.CheckError):
            pd.target_labels(UID, "kube-dns")
        foreign = DelaySpace(SPACE.profile, (*SPACE.target_order[:-1], "kube-dns"))
        with self.assertRaises(pd.CheckError):
            pd.build_plan(RUN, DelayCommand(foreign, PAIR.delays_ms), UID, fixture()[0], self.pods)

    def test_bad_run_or_unsupported_dose(self):
        with self.assertRaises(pd.CheckError):
            pd.build_plan("all", PAIR, UID, self.expected, self.pods)
        for dose in (-1, 100, 1501, True, 50.0):
            with self.assertRaises(ValueError):
                self.build(DelayCommand(SPACE, (*PAIR.delays_ms[:-1], dose)))
        with self.assertRaises(ValueError):
            self.build(DelayCommand(SPACE, (150, *PAIR.delays_ms[1:])))

    def test_no_selector_widening_or_manifest_edits(self):
        with patch.object(pd.kind_postgres, "labels", return_value={"app.kubernetes.io/component": "database"}):
            with self.assertRaisesRegex(pd.CheckError, "Unsafe store selector"):
                self.build()
        plan = self.build()
        row = plan["resources"][1]
        spec = row["spec"]
        for obj, change in (
            (spec["selector"], {"labelSelectors": {"app.kubernetes.io/component": "database"}}),
            (spec["selector"], {"namespaces": ["default"]}),
            (spec["selector"], {"pods": {"kube-system": ["coredns"]}}),
            (spec, {"duration": "3600s"}), (spec, {"mode": "all"}), (spec, {"action": "loss"}),
            (spec["delay"], {"latency": "125ms"}), (row["metadata"]["labels"], {"run-id": UID}),
            (row["metadata"], {"namespace": "default"}), (plan, {"resources": [row]}),
        ):
            with patch.dict(obj, change), self.assertRaises(pd.CheckError):
                pd.verify_plan(plan, RUN, PAIR, UID, self.expected, self.pods)


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.expected, self.pods = fixture()
        self.ns = {"metadata": {"name": "bfd-store", "uid": UID, "annotations": {pd.INJECT: "enabled"}},
                   "status": {"phase": "Active"}}
        self.lab = Mock()
        self.lab.kube.side_effect = self.read
        self.store = Mock(revision="a" * 40)
        self.store.snapshot.return_value = self.expected
        self.store.objects.return_value = deepcopy(self.pods)
        self.manifest = {"source": {"commit": self.store.revision}, "delays_ms": list(PAIR.delays_ms)}
        self.receipt = {"passed": True, "stage_sha256": HEAD}
        self.held = False
        self.lock = self.replace(pd, "locked_lab", side_effect=self.acquire)
        self.verify = self.replace(pd.rr, "verify", return_value=(self.manifest, self.receipt, HEAD))
        self.replace(pd.rr, "source", return_value=self.manifest["source"])
        self.release = self.replace(pd, "verify_release", return_value={"store_namespace_uid": UID})
        self.replace(pd, "Store", return_value=self.store)
        self.inventory = self.replace(pd.kind_services, "inventory", return_value=self.expected)
        self.replace(pd.subprocess, "run", side_effect=AssertionError)

    def replace(self, module, name, **kwargs):
        p = patch.object(module, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    @contextmanager
    def acquire(self, *args, **kwargs):
        if self.held:
            raise pd.CheckError("Another lab operation is active")
        self.held = True
        try:
            yield self.lab
        finally:
            self.held = False

    def read(self, *args):
        self.assertTrue(self.held)
        allowed = {("get", "namespaces", "-o", "json"): [self.ns],
                   ("get", "pods", "-n", "bfd-store", "-o", "json"): self.pods}
        return json.dumps({"items": allowed[args]})

    def preview(self):
        return pd.preview("default", RUN, HEAD, "bfd-store")

    def test_preview_under_lock_and_recheck_evidence(self):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(pd.main([RUN, "--context", "default", "--expect", HEAD, "--opt-in", "bfd-store"]), 0)
        data = json.loads(out.getvalue())
        self.assertTrue(data["preview_only"])
        self.assertEqual(data["plan_sha256"], pd.rr.digest(data["plan"]))
        self.assertEqual(len(data["plan"]["resources"]), 2)
        self.lock.assert_called_once_with("default", check_resources=True, existing_only=True)
        self.release.assert_called_once_with(self.lab)
        self.store.guard.assert_called_once()
        self.assertEqual(self.verify.call_count, 2)
        self.verify.assert_called_with(RUN, HEAD)
        self.assertFalse(self.held)

    def test_parallel_owner_blocks_access(self):
        with self.acquire(), self.assertRaises(pd.CheckError):
            self.preview()
        self.verify.assert_not_called()
        self.lab.kube.assert_not_called()

    def test_both_opt_ins_required_and_namespace_must_be_owned(self):
        with self.assertRaises(pd.CheckError):
            pd.preview("default", RUN, HEAD, None)
        self.lock.assert_not_called()
        for change in ({"annotations": {}}, {"uid": RUN}, {"name": "default"}, {"deletionTimestamp": "now"}):
            with patch.dict(self.ns["metadata"], change), self.assertRaises(pd.CheckError):
                self.preview()
            self.assertFalse(self.held)
        self.lab.kube.side_effect = None
        self.lab.kube.return_value = json.dumps({"items": [self.ns, self.ns]})
        with self.assertRaises(pd.CheckError):
            self.preview()

    def test_stale_evidence_or_failed_release_stops_preview(self):
        for change in ({"passed": False}, {"stage_sha256": "0" * 64}):
            with patch.dict(self.receipt, change), self.assertRaises(pd.CheckError):
                self.preview()
        self.release.assert_not_called()
        self.release.side_effect = pd.CheckError("Active experiment")
        with self.assertRaises(pd.CheckError):
            self.preview()
        self.lab.kube.assert_not_called()

    def test_revoked_opt_in_or_changed_trial_blocks_output(self):
        self.lab.kube.side_effect = [json.dumps({"items": [self.ns]}), json.dumps({"items": self.pods}),
                                     json.dumps({"items": []})]
        with self.assertRaises(pd.CheckError):
            self.preview()
        self.lab.kube.side_effect = self.read
        self.verify.side_effect = [(self.manifest, self.receipt, HEAD), ValueError("Changed evidence")]
        with self.assertRaises(ValueError):
            self.preview()
        self.assertFalse(self.held)

    def test_second_snapshot_catches_replacement_and_restart(self):
        other = deepcopy(self.expected)
        other["payment"]["restarts"] = 1
        self.inventory.return_value = other
        with self.assertRaises(pd.CheckError):
            self.preview()
        self.inventory.return_value = self.expected
        self.store.objects.return_value[-1]["metadata"]["uid"] = RUN
        with self.assertRaises(pd.CheckError):
            self.preview()
        self.assertFalse(self.held)
