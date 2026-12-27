"""Verify collector permissions, discovery, raw samples and failure handling offline."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "apps/store")]
from bootstrap_kind import CheckError, NODE, NAMESPACE
from http_service import management_routes
from kind_postgres import HOSTS
from kind_services import ROLES
import kind_telemetry as lab
import prometheus_config as prom
from store_metrics import Metrics
import telemetry as t


TARGETS = {name: {"name": name + "-pod", "uid": name + "-uid"} for name in (*ROLES, *HOSTS.values())}


def samples():
    rows = []

    def add(metric, step=5, **tags):
        rows.append({"metric": {"__name__": metric, **tags},
                     "values": [[i, "1"] for i in range(step, 61, step)]})

    add("up", job="kubelet")
    for name in ROLES:
        labels = dict(job="store", role=name, pod=TARGETS[name]["name"], pod_uid=TARGETS[name]["uid"])
        add("up", **labels)
        for key in (t.INFO, t.CPU, t.RSS):
            add(key, service=name, **labels)
        if name in HOSTS:
            for key in (t.READY, t.AGE):
                add(key, service=name, database=HOSTS[name], **labels)
    for target in TARGETS.values():
        for key in (t.POD_CPU, t.POD_MEMORY):
            add(key, 10, job="kubelet", namespace=NAMESPACE, pod=target["name"])
    return rows


def first(rows, metric):
    return next(row for row in rows if row["metric"]["__name__"] == metric)


class Configuration(unittest.TestCase):
    def setUp(self):
        self.docs = prom.manifests("sample", "192.0.2.1", "public certificate")
        self.resources = {doc["kind"]: doc for doc in self.docs}

    def test_scoped_permissions_and_private_listener(self):
        self.assertEqual(len(self.resources), 8)
        self.assertEqual(self.resources["Role"]["metadata"]["namespace"], NAMESPACE)
        self.assertEqual(self.resources["Role"]["rules"], [
            {"apiGroups": [""], "resources": ["pods"], "verbs": ["list", "watch"]}])
        self.assertEqual(self.resources["ClusterRole"]["rules"], [
            {"apiGroups": [""], "resources": ["nodes/metrics"], "resourceNames": [NODE], "verbs": ["get"]}])
        for kind in ("RoleBinding", "ClusterRoleBinding"):
            self.assertEqual(self.resources[kind]["subjects"], [
                {"kind": "ServiceAccount", "name": prom.NAME, "namespace": prom.MONITOR}])
        self.assertNotIn("Service", self.resources)
        pod = self.resources["Pod"]
        self.assertNotEqual(pod["metadata"]["namespace"], NAMESPACE)
        container, = pod["spec"]["containers"]
        self.assertRegex(container["image"], r"^prom/prometheus:v[\d.]+@sha256:[a-f0-9]{64}$")
        self.assertIn("--web.listen-address=127.0.0.1:9090", container["args"])
        self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])

    def test_discovery_limits_and_source_timestamps(self):
        config = json.loads(self.resources["ConfigMap"]["data"]["prometheus.yml"])
        self.assertEqual(config["global"], {"scrape_interval": "5s", "scrape_timeout": "4s"})
        app, node = config["scrape_configs"]
        discovery, = app["kubernetes_sd_configs"]
        self.assertEqual(discovery["namespaces"]["names"], [NAMESPACE])
        self.assertIn("lab-uid=sample", discovery["selectors"][0]["label"])
        keep = app["relabel_configs"][0]["regex"]
        for role in ROLES:
            self.assertRegex("Running;management;9090;" + role, keep)
        self.assertNotRegex("Running;postgres;5432;catalog-db", keep)
        self.assertNotIn("authorization", app)
        self.assertFalse(app["honor_timestamps"])
        self.assertTrue(node["honor_timestamps"])
        self.assertFalse(node["follow_redirects"])
        self.assertEqual(node["metrics_path"], "/metrics/resource")
        self.assertEqual(node["tls_config"], {"ca_file": "/etc/bfd/kubelet.crt", "server_name": NODE})
        self.assertEqual(node["static_configs"], [{"targets": ["192.0.2.1:10250"]}])

    def test_refuse_an_invalid_certificate(self):
        mock = Mock()
        mock.kube.return_value = json.dumps({"status": {"addresses": [
            {"type": "InternalIP", "address": "172.20.0.2"}]}})
        mock.docker.return_value = "unexpected content"
        with self.assertRaisesRegex(CheckError, "certificate"):
            lab.node_inputs(mock)

    def test_stop_on_existing_namespace(self):
        with patch.object(lab.subprocess, "run", return_value=Mock(returncode=1)) as run:
            with self.assertRaisesRegex(CheckError, "Namespace"):
                lab.install(Mock(kubectl=["kubectl"]), self.docs)
        run.assert_called_once()
        self.assertIn("create", run.call_args.args[0])

    def test_reject_modified_access_or_collector(self):
        objects = deepcopy(self.docs)
        for doc in objects:
            doc["metadata"]["uid"] = doc["kind"]
        objects[-1]["status"] = {"containerStatuses": [
            {"ready": True, "containerID": "cid", "imageID": "image", "restartCount": 0}]}
        machine = Mock()
        machine.kube.side_effect = lambda _, kind, *args: json.dumps(next(d for d in objects if d["kind"] == kind))
        self.assertEqual(lab.identity(machine, self.docs)["container"], "cid")
        objects[-1]["spec"]["containers"][0]["args"].append("--web.enable-admin-api")
        with self.assertRaisesRegex(CheckError, "pod"):
            lab.identity(machine, self.docs)
        objects[4]["rules"][0]["resources"].append("nodes/proxy")
        with self.assertRaisesRegex(CheckError, "rules"):
            lab.identity(machine, self.docs)


class Readiness(unittest.TestCase):
    def test_probe_age_failure_and_recovery(self):
        metrics = Metrics("order")
        ready = Mock(side_effect=[False, True, RuntimeError("unavailable")])
        routes = management_routes("order", ready, metrics)
        probe = routes["GET", "/readyz"]
        self.assertNotIn(b"store_sql", routes["GET", "/metrics"](None, None)[1])
        ready.assert_not_called()
        with patch("store_metrics.perf_counter_ns", side_effect=[0, 3_000_000_000]):
            self.assertEqual(probe(None, None)[0], 503)
            raw = metrics.render()
        labels = b'{service="order",database="order-db"}'
        self.assertIn(b"store_sql_ready" + labels + b" 0", raw)
        self.assertIn(b"store_sql_ready_age_seconds" + labels + b" 3.0", raw)
        self.assertEqual(probe(None, None)[0], 200)
        self.assertIn(b"store_sql_ready" + labels + b" 1", metrics.render())
        with self.assertRaises(RuntimeError):
            probe(None, None)
        self.assertIn(b"store_sql_ready" + labels + b" 0", metrics.render())
        self.assertNotIn(b"store_dependency_requests_total{", metrics.render())

    def test_gateway_has_no_sql(self):
        metrics = Metrics("gateway")
        management_routes("gateway", lambda: True, metrics)["GET", "/readyz"](None, None)
        self.assertNotIn(b"store_sql", metrics.render())


class Coverage(unittest.TestCase):
    def test_complete_native_samples(self):
        report = t.audit(TARGETS, samples(), 60)
        self.assertEqual(report["problems"], [])
        self.assertEqual(len(report["series"]), 57)
        self.assertEqual(sum(r["count"] == 6 for r in report["series"]), 22)
        self.assertEqual(sum(r["metric"] == "up" and r["count"] == 12 for r in report["series"]), 7)
        self.assertTrue(t.RAW.endswith("[60s]"))

    def test_missing_ambiguous_or_foreign(self):
        for defect in ("missing", "extra", "uid", "namespace", "database"):
            rows = samples()
            if defect == "missing":
                rows.pop()
            elif defect == "extra":
                rows.append(deepcopy(rows[0]))
            elif defect == "uid":
                first(rows, t.INFO)["metric"]["pod_uid"] = "replacement"
            elif defect == "database":
                first(rows, t.READY)["metric"]["database"] = "wrong-db"
            else:
                first(rows, t.POD_CPU)["metric"]["namespace"] = "other"
            self.assertTrue(t.audit(TARGETS, rows, 60)["problems"], defect)

    def test_bad_values_and_resets(self):
        for metric, value in [("up", "0"), (t.READY, "0"), (t.AGE, "10.1"), (t.CPU, "0.5"),
                              (t.POD_CPU, "0"), (t.POD_MEMORY, "NaN"), (t.RSS, "0"), (t.INFO, "+Inf")]:
            rows = samples()
            first(rows, metric)["values"][2][1] = value
            self.assertTrue(t.audit(TARGETS, rows, 60)["problems"], metric)

    def test_incomplete_or_reused_timestamps(self):
        for metric, index, stamp in [(t.POD_CPU, 2, 20), ("up", 0, 0), (t.INFO, 1, 10.1),
                                     (t.RSS, -1, 61), (t.POD_MEMORY, 2, 5)]:
            rows = samples()
            first(rows, metric)["values"][index][0] = stamp
            self.assertTrue(t.audit(TARGETS, rows, 60)["problems"], metric)
        for metric, count in [(t.READY, 1), (t.POD_MEMORY, 3), ("up", 1)]:
            rows = samples()
            del first(rows, metric)["values"][-count:]
            self.assertTrue(t.audit(TARGETS, rows, 60)["problems"], metric)

    def test_failed_coverage_retains_evidence(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(lab.time, "sleep"), \
                patch.object(lab, "query", side_effect=[[65, "65"], samples()[:-1]]):
            directory = Path(folder)
            with self.assertRaisesRegex(CheckError, "Incomplete"):
                lab.collect("unused", directory, TARGETS)
            self.assertTrue((directory / "samples.json").is_file())
            data = json.loads((directory / "coverage.json").read_bytes())
            self.assertIn("missing", data["problems"][0])
            self.assertFalse((directory / "success.json").exists())


if __name__ == "__main__":
    unittest.main()
