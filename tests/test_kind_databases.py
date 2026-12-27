"""Exercise database rendering and acceptance checks without Docker or a cluster."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "apps/store"))
import fixtures
import kind_probe
import kind_databases as kd
import kind_postgres as pg
from kind_db_checks import matrix, replacement, topology


UID = "test-lab"
IMAGE = "bfd-db-tools:test"


def resources():
    items = []
    for i, (owner, host) in enumerate(pg.HOSTS.items(), 1):
        sts = pg.statefulset(UID, owner)
        svc = pg.service(UID, owner)
        sts["metadata"]["uid"] = "set-" + host
        svc["metadata"]["uid"] = "service-" + host
        sts["status"] = {"readyReplicas": 1}
        name, ip = host + "-0", f"10.0.0.{i}"
        tags = pg.labels(UID, owner, "database")
        claim = pg.resource("PersistentVolumeClaim", "data-" + name, tags,
                            spec={"volumeName": "disk-" + host}, status={"phase": "Bound"})
        claim["metadata"]["uid"] = "claim-" + host
        pod = pg.resource("Pod", name, tags, spec=deepcopy(sts["spec"]["template"]["spec"]),
                          status={"conditions": [{"type": "Ready", "status": "True"}], "podIP": ip})
        pod["metadata"].update(uid="pod-" + host, ownerReferences=[{"controller": True, "uid": "set-" + host}])
        pod["spec"]["volumes"].append({"name": "data", "persistentVolumeClaim": {"claimName": "data-" + name}})
        target = {"kind": "Pod", "name": name, "uid": "pod-" + host}
        part = pg.resource("EndpointSlice", host + "-slice", {"kubernetes.io/service-name": host},
                           endpoints=[{"conditions": {"ready": True}, "addresses": [ip], "targetRef": target}])
        part["metadata"]["ownerReferences"] = [{"controller": True, "uid": "service-" + host}]
        items.extend([sts, svc, pod, claim, part])
    return items


def reports():
    result = {}
    _, manifest = fixtures.generate()
    for owner in pg.HOSTS:
        versions = {"1": str(uuid4()), "2": str(uuid4())}
        rows = manifest["owners"][owner]["rows"]
        if owner == "inventory":
            rows["product_ids"] = 80
        result[owner] = {"owner": owner, "server": 160000, "versions": versions, "rows": rows,
                         "instances": {owner: versions["1"]}, "denied": 4,
                         "rejected_databases": sorted(pg.HOSTS.keys() - {owner})}
    return result


class ManifestTests(unittest.TestCase):
    def test_probe_uses_pinned_owner_snapshots(self):
        datasets, manifest = fixtures.generate()
        files = {f"{owner}.json": fixtures.encode(data) for owner, data in datasets.items()}
        files["manifest.json"] = fixtures.encode(manifest)
        with patch.object(Path, "read_bytes", lambda p: files[p.name]):
            for owner in pg.HOSTS:
                tables = kind_probe.expected_rows(owner)
                if owner == "inventory":
                    self.assertEqual(len(tables.pop("product_ids")), 80)
                self.assertEqual(datasets[owner], tables)
            files["pricing.json"] = b"{}"
            with self.assertRaisesRegex(ValueError, "snapshot"):
                kind_probe.expected_rows("pricing")

    def test_preview_has_no_secrets(self):
        plan = list(pg.preview())
        self.assertEqual(len(plan), 21)
        self.assertNotIn("stringData", json.dumps(plan))
        for item in plan:
            self.assertEqual(item["metadata"]["namespace"], "bfd-store")
            self.assertNotEqual(item["kind"], "Secret")

    def test_registry_drift(self):
        bad = deepcopy(pg.REGISTRY)
        bad["interfaces"]["postgresql"]["port"] = 5433
        with self.assertRaises(kd.CheckError):
            pg.layout(bad)
        bad = deepcopy(pg.REGISTRY)
        bad["targets"].pop()
        with self.assertRaises(ValueError):
            pg.layout(bad)

    def test_one_claim_and_two_credentials_per_database(self):
        values = set()
        for owner, host in pg.HOSTS.items():
            secrets = list(pg.credentials(UID, owner))
            self.assertEqual([s["metadata"]["name"] for s in secrets], [host + "-admin", host + "-app"])
            for secret in secrets:
                self.assertTrue(secret["immutable"])
                self.assertRegex(secret["stringData"]["password"], r"^[A-Za-z0-9_-]{43}$")
                values.add(secret["stringData"]["password"])
            spec = pg.statefulset(UID, owner)["spec"]
            self.assertEqual(spec["replicas"], 1)
            self.assertEqual(spec["serviceName"], host)
            self.assertEqual(spec["persistentVolumeClaimRetentionPolicy"],
                             {"whenDeleted": "Retain", "whenScaled": "Retain"})
            claim, = spec["volumeClaimTemplates"]
            self.assertEqual(claim["spec"]["accessModes"], ["ReadWriteOnce"])
            pod = spec["template"]["spec"]
            self.assertFalse(pod["automountServiceAccountToken"])
            container, = pod["containers"]
            self.assertIn("@sha256:", container["image"])
            self.assertIn("pg_isready", container["readinessProbe"]["exec"]["command"])
            self.assertFalse(pod.get("hostNetwork"))
            self.assertNotIn("hostPort", container["ports"][0])
            self.assertEqual(pg.service(UID, owner)["spec"]["clusterIP"], "None")
        self.assertEqual(len(values), 10)

    def test_jobs_do_not_match_database_selectors_or_share_credentials(self):
        for owner, host in pg.HOSTS.items():
            for mode, role in (("migrate", "admin"), ("check", "app")):
                template = pg.job(UID, owner, IMAGE, mode)["spec"]["template"]
                self.assertNotEqual(template["metadata"]["labels"], pg.service(UID, owner)["spec"]["selector"])
                pod = template["spec"]
                self.assertFalse(pod["automountServiceAccountToken"])
                volume, = pod["volumes"]
                self.assertEqual(volume["secret"]["secretName"], host + "-" + role)
                container, = pod["containers"]
                self.assertEqual(container["imagePullPolicy"], "Never")
                self.assertEqual(container["volumeMounts"][0]["mountPath"], f"/run/secrets/{owner}_{role}")
                self.assertEqual(container["command"][2], f"migrate_{owner}.py" if mode == "migrate"
                                 else "kind_probe.py")


class AcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.items = resources()
        self.db = kd.Databases(Mock(kubectl=["kubectl", "--kubeconfig", "private"]), UID, IMAGE)

    def test_stable_map(self):
        self.assertEqual(topology(self.items, UID).keys(), pg.HOSTS.keys())
        with self.assertRaises(kd.CheckError):
            topology(self.items, "another-lab")

    def test_reject_bad_endpoints_and_pods(self):
        for index, key, value in [(1, "type", "NodePort"), (1, "externalIPs", ["127.0.0.1"]),
                                  (2, "hostNetwork", True), (3, "volumeName", "disk-inventory-db")]:
            items = deepcopy(self.items)
            items[index]["spec"][key] = value
            with self.assertRaises(kd.CheckError):
                topology(items, UID)
        for field, value in [("addresses", ["10.0.0.9"]), ("conditions", {"ready": False}),
                             ("targetRef", {"kind": "Pod", "uid": "other"})]:
            items = deepcopy(self.items)
            items[4]["endpoints"][0][field] = value
            with self.assertRaises(kd.CheckError):
                topology(items, UID)
        with self.assertRaises(kd.CheckError):
            topology(self.items + [self.items[4]], UID)

    def test_access_matrix_requires_all_25_results(self):
        data = reports()
        matrix(data)
        for key, value in [("server", 150000), ("denied", 3), ("rows", {}), ("rejected_databases", ["order"] * 4),
                           ("instances", {}), ("versions", data["order"]["versions"])]:
            bad = deepcopy(data)
            bad["catalog"][key] = value
            with self.assertRaises(kd.CheckError):
                matrix(bad)
        del data["payment"]
        with self.assertRaises(kd.CheckError):
            matrix(data)

    def test_only_one_uid_may_change(self):
        state = topology(self.items, UID)
        state["inventory"]["database"] = reports()["inventory"]
        after = deepcopy(state)
        after["inventory"]["pod"] = "new"
        replacement(state, after, "inventory")
        for owner, key in [("pricing", "pod"), ("inventory", "pvc"), ("inventory", "volume"),
                           ("inventory", "database")]:
            bad = deepcopy(after)
            bad[owner][key] = "changed"
            with self.assertRaises(kd.CheckError):
                replacement(state, bad, "inventory")
        with self.assertRaises(kd.CheckError):
            replacement(state, state, "inventory")

    def test_stale_claim_stops_install_before_creating_secrets(self):
        self.db.kubectl = Mock(return_value="persistentvolumeclaim/data-catalog-db-0")
        with self.assertRaisesRegex(kd.CheckError, "fresh"):
            self.db.install()
        self.db.kubectl.assert_called_once()

    def test_secret_only_on_stdin_and_no_error_echo(self):
        obj = next(pg.credentials(UID, "order"))
        secret = obj["stringData"]["password"]
        failure = subprocess.CompletedProcess([], 1, b"", secret.encode())
        with patch.object(kd.subprocess, "run", return_value=failure) as call, \
                self.assertRaises(kd.CheckError) as error:
            self.db.create(obj)
        self.assertNotIn(secret, str(call.call_args.args))
        self.assertIn(secret.encode(), call.call_args.kwargs["input"])
        self.assertNotIn(secret, str(error.exception))

    def test_initialization_order_and_application_checks(self):
        events = []
        self.db.fresh = lambda: events.append("fresh")
        self.db.create = lambda obj: events.append(obj["kind"])
        self.db.wait_ready = lambda: events.append("ready")
        self.db.run_job = lambda owner, mode: events.append((owner, mode))
        self.db.install()
        self.assertEqual(events, ["fresh", "ConfigMap"] + ["Secret", "Secret", "Service", "StatefulSet"] * 5
                         + ["ready"] + [(owner, "migrate") for owner in pg.HOSTS])
        data = reports()
        self.db.run_job = lambda owner, mode: data[owner]
        self.db.snapshot = lambda: topology(self.items, UID)
        result = self.db.check()
        self.assertEqual(result["payment"]["database"]["rows"], {"authorizations": 0})

    def test_replacement_is_bound_to_the_verified_uid(self):
        current = topology(self.items, UID)
        before = {k: {**v, "database": {}} for k, v in current.items()}
        after = deepcopy(before)
        after["catalog"]["pod"] = "new"
        self.db.lab.run.return_value = UID
        self.db.snapshot = Mock(return_value=current)
        self.db.kubectl = Mock()
        self.db.wait_ready = Mock()
        self.db.check = Mock(return_value=after)
        self.db.replace("catalog", before)
        call = self.db.kubectl.call_args
        self.assertIn("/api/v1/namespaces/bfd-store/pods/catalog-db-0/eviction", call.args)
        self.assertEqual(call.kwargs["body"]["deleteOptions"]["preconditions"]["uid"], "pod-catalog-db")
        current["pricing"]["pod"] = "replacement"
        with self.assertRaises(kd.CheckError):
            self.db.replace("catalog", before)
        self.db.kubectl.assert_called_once()


if __name__ == "__main__":
    unittest.main()
