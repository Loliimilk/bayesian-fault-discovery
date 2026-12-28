"""Exercise Helm boundaries and simulated Kubernetes inventories without a lab."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import chaos_chart as chart
import kind_chaos as kc
from bootstrap_kind import CheckError


def rendered():
    return "\n".join([f"kind: CustomResourceDefinition\n  name: {n}" for n in chart.CRDS] +
                     [f"kind: {k}\n  image: {img}" for k, img in zip(("Deployment", "DaemonSet"),
                                                                      chart.IMAGES.values())])


class ChartTests(unittest.TestCase):
    def test_plan_is_offline_and_values_are_pinned(self):
        with patch("subprocess.run", side_effect=AssertionError), patch.object(kc, "locked_lab") as lock, \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(kc.main(["plan"]), 0)
        lock.assert_not_called()
        plan = json.loads(out.getvalue())
        self.assertEqual(plan["kubernetes_context"], "kind-bfd-lab")
        self.assertEqual(plan["namespace_opt_ins_created"], [])
        self.assertEqual(plan["chart_version"], "2.8.10")
        chart.checked(chart.VALUES, chart.VALUES_SHA)
        for img in chart.IMAGES.values():
            self.assertIn(img.split(":", 1)[1], chart.VALUES.read_text())
        self.assertEqual(chart.check_render(rendered())["CustomResourceDefinition"], 23)

    def test_registry_substitution_fails_even_with_same_digest(self):
        self.assertIn("  registry: ghcr.io", chart.VALUES.read_text().splitlines())
        for image in chart.IMAGES.values():
            self.assertTrue(image.startswith("ghcr.io/chaos-mesh/"))
            substitute = image.replace("ghcr.io/", "cr.chaos-mesh.dev/")
            with self.subTest(image=image), self.assertRaises(CheckError):
                chart.check_render(rendered().replace(image, substitute))

    def test_unverified_bytes_never_reach_helm(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(chart, "helm") as helm:
            folder = Path(tmp).resolve()
            source = folder / "test.tgz"
            source.write_bytes(b"fixture")
            path = folder / "cache" / "test.tgz"
            with patch.object(chart, "CHART", path):
                with self.assertRaises(CheckError):
                    chart.prepare(source)
                self.assertFalse(path.exists())
                with patch.object(chart, "CHART_SHA", sha256(b"fixture").hexdigest()):
                    chart.prepare(source)
                    self.assertEqual(path.read_bytes(), b"fixture")
                    path.write_bytes(b"changed")
                    for action in (chart.prepare, chart.render):
                        with self.assertRaises(CheckError):
                            action()
                    self.assertEqual(path.read_bytes(), b"changed")
            helm.assert_not_called()

    def test_render_rejects_wrong_image_missing_definition_and_active_fault(self):
        base = rendered()
        for bad in (base.replace(chart.IMAGES[kc.DAEMON], "different"), base.replace(kc.NETWORK, "other"),
                    base + "\nkind: NetworkChaos", base + "\n  image: unexpected"):
            with self.assertRaises(CheckError):
                chart.check_render(bad)

    def test_private_context_and_no_ambient_helm_overrides(self):
        lab = Mock(config=Path("dedicated.conf"))
        with patch.dict(os.environ, {"HELM_KUBEAPISERVER": "override", "HELM_DRIVER": "sql",
                                     "KUBECONFIG": "unrelated"}), patch("subprocess.run") as run:
            run.return_value = Mock(returncode=0, stdout=b"[]")
            chart.helm(["list"], lab=lab)
            args = run.call_args.args[0]
            self.assertEqual(args[args.index("--kube-context")+1], "kind-bfd-lab")
            self.assertEqual(args[args.index("--kubeconfig")+1], str(lab.config))
            self.assertEqual(args[args.index("--namespace")+1], "bfd-chaos")
            env = run.call_args.kwargs["env"]
            self.assertFalse(any(k.startswith(("HELM_", "KUBE")) for k in env))
            with self.assertRaises(CheckError):
                chart.helm(["install"])
            run.return_value = Mock(returncode=1, stdout=b"private material")
            with self.assertRaisesRegex(CheckError, "Helm template failed"):
                chart.helm(["template"])


def owner(uid):
    return [{"controller": True, "uid": uid}]


def spec(name):
    container = dict(name=name, image=chart.IMAGES[name])
    result = dict(serviceAccountName=name, containers=[container])
    if name == kc.CONTROLLER:
        container["env"] = [dict(name=k, value="true") for k in ("CLUSTER_SCOPED", "ENABLE_FILTER_NAMESPACE")]
    else:
        result.update(hostPID=True, volumes=[dict(name="socket-path", hostPath=dict(path="/run/containerd"))])
        container.update(command=["daemon", "--runtime", "containerd", "--runtime-socket-path",
                                  "/host-run/containerd.sock"], securityContext=dict(privileged=True),
                         volumeMounts=[dict(name="socket-path", mountPath="/host-run")])
    return result


def workload(name):
    labels = {"meta.helm.sh/release-name": kc.RELEASE, "meta.helm.sh/release-namespace": kc.SPACE}
    meta = dict(uid=name, name=name, namespace=kc.SPACE, generation=1, annotations=labels)
    status = dict(observedGeneration=1)
    if name == kc.CONTROLLER:
        status.update(replicas=1, updatedReplicas=1, readyReplicas=1, availableReplicas=1)
    else:
        status.update(currentNumberScheduled=1, desiredNumberScheduled=1, updatedNumberScheduled=1,
                      numberAvailable=1, numberReady=1, numberMisscheduled=0)
    return dict(metadata=meta, status=status, spec=dict(replicas=1, template=dict(spec=spec(name))))


def pod(name, uid):
    meta = dict(uid=name + "-pod", ownerReferences=owner(uid))
    container = dict(ready=True, imageID=chart.IMAGES[name], state={"running": {}}, restartCount=0)
    status = dict(phase="Running", conditions=[dict(type="Ready", status="True")], containerStatuses=[container])
    return dict(metadata=meta, status=status, spec=dict(spec(name), nodeName=kc.NODE))


class Inventory:
    context = "default"

    def __init__(self):
        self.rows = {"namespaces": [{"metadata": {"name": kc.NAMESPACE}}], "crds": [], "jobs": []}
        self.uid = "store-uid"
        self.release = [{"name": kc.RELEASE, "chart": "chaos-mesh-2.8.10", "status": "deployed"}]
        self.calls = []

    def installed(self):
        self.rows["namespaces"].append({"metadata": {"name": kc.SPACE}})
        self.rows["crds"] = [
            dict(metadata=dict(name=name), status=dict(conditions=[dict(type="Established", status="True")]),
                 spec=dict(versions=[dict(name="v1alpha1", served=True)])) for name in sorted(chart.CRDS)]
        self.rows.update(deployment=workload(kc.CONTROLLER), daemonset=workload(kc.DAEMON),
                         replicasets=[dict(metadata=dict(uid="rs", ownerReferences=owner(kc.CONTROLLER)),
                                           spec=dict(replicas=1))],
                         pods=[pod(kc.CONTROLLER, "rs"), pod(kc.DAEMON, kc.DAEMON)])
        return self

    def helm(self, args, **kwargs):
        self.calls.append(args)
        if args[0] == "install":
            self.installed()
        return json.dumps(self.release)

    def run(self, action):
        assert action == "status"
        return self.uid

    def kube(self, action, resource, *flags):
        assert action == "get"
        if resource.endswith(".chaos-mesh.org"):
            assert "-A" in flags
        result = self.rows.get(resource, [])
        return json.dumps(result if isinstance(result, dict) else {"items": result})


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.lab = Inventory()
        for item in (patch.object(chart, "helm", side_effect=self.lab.helm),
                     patch.object(chart, "render", return_value={"Deployment": 1}),
                     patch.object(chart, "checked"), patch.object(kc, "clean_revision", return_value="a" * 40)):
            item.start()
            self.addCleanup(item.stop)

    def test_install_only_after_matching_plan_then_verify_both_pods(self):
        data = kc.preflight(self.lab)
        self.assertEqual(self.lab.calls, [])
        with redirect_stdout(io.StringIO()):
            result = kc.install(self.lab, data["plan_sha256"])
        self.assertEqual([cmd[0] for cmd in self.lab.calls], ["install", "list"])
        self.assertIn("--wait=watcher", self.lab.calls[0])
        self.assertEqual(result["network_chaos"], 0)
        self.assertEqual(result["pod_network_chaos"], 0)
        self.assertEqual(result["established_crds"], 23)
        self.assertEqual(set(result["pods"]), {kc.CONTROLLER, kc.DAEMON})

    def test_stale_plan_or_failed_ownership_refuses_installation(self):
        token = kc.preflight(self.lab)["plan_sha256"]
        self.lab.uid = "replaced"
        with self.assertRaises(CheckError):
            kc.install(self.lab, token)
        with patch.object(self.lab, "run", side_effect=CheckError("foreign cluster")), self.assertRaises(CheckError):
            kc.install(self.lab, token)
        self.assertEqual(self.lab.calls, [])

    def test_only_existing_locked_lab_and_explicit_confirmation(self):
        with patch.object(kc, "locked_lab") as lock, redirect_stdout(io.StringIO()):
            lock.side_effect = CheckError("unknown engine")
            self.assertEqual(kc.main(["preflight", "--context", "default"]), 1)
            lock.assert_called_once_with("default", check_resources=True, existing_only=True)
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                kc.main(["install", "--context", "default"])
        self.assertEqual(self.lab.calls, [])

    def test_no_adoption_or_namespace_opt_in(self):
        for kind, name in (("namespaces", "other"), ("namespaces", kc.SPACE), ("crds", kc.NETWORK),
                           ("clusterroles", "chaos-mesh-controller")):
            lab = Inventory()
            lab.rows.setdefault(kind, []).append({"metadata": {"name": name}})
            with self.assertRaises(CheckError):
                kc.preflight(lab)
        self.lab.rows["namespaces"][0]["metadata"]["annotations"] = {kc.INJECT: "enabled"}
        with self.assertRaises(CheckError):
            kc.preflight(self.lab)

    def test_refuse_network_objects_or_incomplete_discovery(self):
        self.lab.installed()
        for resource in (kc.NETWORK, kc.POD_NETWORK, "schedules.chaos-mesh.org"):
            with patch.dict(self.lab.rows, {resource: [{"metadata": {"name": "active"}}]}):
                with self.assertRaises(CheckError):
                    kc.verify_release(self.lab)
        with patch.dict(self.lab.rows, {kc.NETWORK: {"items": None}}), self.assertRaises(CheckError):
            kc.verify_release(self.lab)

    def test_foreign_pod_blocks_install_even_in_known_namespace(self):
        approval = kc.preflight(self.lab)["plan_sha256"]
        self.lab.rows["pods"] = [{"metadata": {"namespace": kc.NAMESPACE, "labels": {"lab-uid": "other"}}}]
        with self.assertRaises(CheckError):
            kc.install(self.lab, approval)
        self.assertEqual(self.lab.calls, [])

    def test_helm_failure_does_not_trigger_upgrade_or_deletion(self):
        token = kc.preflight(self.lab)["plan_sha256"]
        chart.helm.side_effect = CheckError("timeout")
        with redirect_stdout(io.StringIO()), self.assertRaises(CheckError):
            kc.install(self.lab, token)
        chart.helm.assert_called_once()
        self.assertEqual(chart.helm.call_args.args[0][0], "install")

    def test_reject_different_patch_release(self):
        self.lab.installed()
        self.lab.release[0]["chart"] = "chaos-mesh-2.8.9"
        with self.assertRaises(CheckError):
            kc.verify_release(self.lab)

    def test_reject_incomplete_or_replaced_crds_and_failed_release(self):
        self.lab.installed()
        self.lab.release[0]["status"] = "failed"
        with self.assertRaises(CheckError):
            kc.verify_release(self.lab)
        self.lab.release[0]["status"] = "deployed"
        unready = deepcopy(self.lab.rows["crds"])
        unready[0]["status"]["conditions"][0]["status"] = "False"
        for crds in (self.lab.rows["crds"][:-1], unready):
            with patch.dict(self.lab.rows, crds=crds), self.assertRaises(CheckError):
                kc.verify_release(self.lab)

    def test_reject_wrong_node_pod_owner_and_images(self):
        self.lab.installed()
        daemon = self.lab.rows["pods"][1]
        container = daemon["status"]["containerStatuses"][0]
        container["imageID"] = kc.CONFIG_IDS[kc.DAEMON]
        kc.verify_release(self.lab)
        for target, key, value in [(daemon["spec"], "nodeName", "other"),
                                   (daemon["metadata"], "ownerReferences", owner("other")),
                                   (container, "imageID", "sha256:wrong"), (container, "ready", False),
                                   (daemon["spec"]["containers"][0], "image", "floating"),
                                   (daemon["spec"], "hostPID", False),
                                   (self.lab.rows["daemonset"]["status"], "numberReady", 0)]:
            with patch.dict(target, {key: value}), self.assertRaises(CheckError):
                kc.verify_release(self.lab)

    def test_disabled_filter_or_wrong_runtime_blocks_acceptance(self):
        self.lab.installed()
        controller, daemon = self.lab.rows["pods"]
        controller["spec"]["containers"][0]["env"][1]["value"] = "false"
        with self.assertRaises(CheckError):
            kc.verify_release(self.lab)
        controller["spec"] = dict(spec(kc.CONTROLLER), nodeName=kc.NODE)
        daemon["spec"]["volumes"][0]["hostPath"]["path"] = "/wrong"
        with self.assertRaises(CheckError):
            kc.verify_release(self.lab)


if __name__ == "__main__":
    unittest.main()
