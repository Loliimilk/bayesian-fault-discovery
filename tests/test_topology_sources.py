"""Build the graph from rendered Kubernetes objects and actual loopback handlers."""
from contextlib import redirect_stdout, nullcontext
from copy import deepcopy
from hashlib import sha256
import io
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import freeze_topology as cli
import load_evidence as evidence
import record_run as rr
from bootstrap_kind import NAMESPACE, CheckError
from fault_discovery.topology_sources import configured, observed, reconcile
from test_kind_store import UID, objects, find
import test_load_evidence as archive
import test_store_metrics as store
from test_telemetry import samples


REGISTRY = json.loads((ROOT / "contracts/targets.json").read_bytes())
WINDOW = [archive.SETUP + 20_000, archive.SETUP + 60_000]


def config(items):
    return configured(items, NAMESPACE, UID)


def matrix(rendered, targets):
    """Use real metric labels and counts with a synthetic five-second scrape clock."""
    calls = []
    end = archive.SETUP // 1000 + 65
    for name, raw in rendered.items():
        for metric in ("store_http_requests_total", "store_dependency_requests_total"):
            for key, count in store.samples(raw, metric).items():
                tags = dict(re.findall(r'(\w+)="([^"]*)"', key))
                tags.update(__name__=metric, job="store", role=name,
                            pod=targets[name]["name"], pod_uid=targets[name]["uid"])
                values = [[end-i, str(count if i <= 30 else 0)] for i in range(55, -1, -5)]
                calls.append({"metric": tags, "values": values})
    return calls


def health(targets):
    rows = samples()
    for row in rows:
        labels = row["metric"]
        for pair in row["values"]:
            pair[0] += archive.SETUP // 1000 + 5
        if labels["job"] == "store":
            target = targets[labels["role"]]
            labels.update(pod=target["name"], pod_uid=target["uid"])
        elif "pod" in labels:
            labels["pod"] = labels["pod"].removesuffix("-pod")
    return rows


def edge(rows, route, caller, target):
    return next(row for row in rows if row["metric"].get("route") == route
                and row["metric"]["service"] == caller and row["metric"]["target"] == target)


def create_archive(root, calls, *, late=False):
    """Seal a local test control with synthetic k6 and controller evidence."""
    plan, docs, context = archive.fixture()
    run = plan["run_id"]
    context["namespace_uid"] = UID
    items = objects()
    ids = {(o["kind"], o["metadata"]["name"]): o["metadata"]["uid"] for o in items
           if o["kind"] in {"Service", "Deployment", "StatefulSet"}}
    context["configuration"] = evidence._configuration(items, UID, {"objects": ids})
    trial = root / "runs/trials" / run
    for name, data in rr.inputs(ROOT):
        rr.publish(trial / "inputs" / name, data)
    rr.publish(trial / "run.json", rr.encode(plan))
    ready = rr.stage(plan, rr.utc(), rr.utc(), True)
    rr.publish(trial / "readiness.json", rr.encode(ready))
    head = ready["stage_sha256"]
    folder = root / "runs/load" / run

    def save(name, value):
        rr.publish(folder / (name + ".json"), rr.encode(value))

    save("intent", dict(run_id=run, readiness_sha256=head, namespace_uid=UID,
                        namespace=docs[0]["metadata"]["name"], resources_sha256=rr.digest(docs)))
    save("initial", dict(node="node", targets=context["before"], bindings={}, monitor={"Pod": "prom"}))
    for doc in docs:
        save(doc["kind"], dict(name=doc["metadata"]["name"], uid=context["resources"][doc["kind"]]))
    save("reader", {"uid": "reader"})
    for i, sample in enumerate(context["samples"]):
        save(f"sample-{i:03d}", sample)
    copied = {}
    for suffix, raw in archive.capture(plan, late).items():
        name = archive.POD + "." + suffix
        rr.publish(folder / name, raw)
        copied[name] = sha256(raw).hexdigest()

    lab = Mock()
    state = dict(ready=True, containerID="monitor", restartCount=0)
    lab.kube.return_value = json.dumps({"metadata": {"uid": "prom"}, "status": {"containerStatuses": [state]}})
    before = dict(targets=context["before"], monitor=dict(Pod="prom", container="monitor", restarts=0))
    traffic = [{"metric": {"service": "gateway", "operation": op}, "value": [0, "1"]}
               for op in ("browse", "checkout")]
    responses = [health(context["before"]), traffic, traffic, traffic, calls]
    with patch.object(evidence, "forward", return_value=nullcontext("localhost")), \
            patch.object(evidence, "clock"), patch.object(evidence.telemetry, "query", side_effect=responses):
        metrics = evidence._metrics(lab, before, (archive.SETUP + 65_000) / 1000)
    journals = {"settled": True, "order": {"counts": {"confirmed": 720}}}
    return evidence.seal(folder, plan, head, docs, context, copied, metrics, journals)["archive_sha256"]


class TopologyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        first, both, _ = store.capture()
        cls.targets = archive.fixture()[2]["before"]
        cls.calls = matrix(both, cls.targets)
        cls.browse = matrix(first, cls.targets)
        cls.raw = health(cls.targets)
        cls.config = config(objects())

    def graph(self, calls, raw=None):
        routes = observed(calls, self.raw if raw is None else raw, self.targets, WINDOW)
        return reconcile(self.config, routes, REGISTRY, store.GRAPH)

    def test_six_handlers_and_five_owned_databases(self):
        graph = self.graph(self.calls)
        self.assertEqual(graph["problems"], [])
        self.assertEqual(len(graph["nodes"]), 11)
        self.assertEqual(len(graph["edges"]), 12)
        self.assertEqual(sum(p == "http" for p, _, _ in graph["edges"]), 7)
        self.assertEqual(len(graph["routes"]["browse"]), 6)
        self.assertEqual(len(graph["routes"]["checkout"]), 8)
        for route in graph["routes"].values():
            self.assertIn(["sql", "inventory", "inventory-db"], route)
            self.assertIn(["sql", "pricing", "pricing-db"], route)

    def test_config_uses_actual_hosts_and_local_service_dns(self):
        items = objects()
        dep = find(items, "Deployment", "gateway")
        env = dep["spec"]["template"]["spec"]["containers"][0]["env"]
        env[0].update(name="CATALOG_URL", value="http://catalog.bfd-store.svc.cluster.local:8080/api/products")
        self.assertEqual(config(items), self.config)
        env[0]["value"] = "http://catalog.foreign.svc.cluster.local:8080"
        with self.assertRaises(ValueError):
            config(items)
        env[0].update(name="CATALOG_HOST", value="payment")
        changed = config(items)
        self.assertIn(["http", "gateway", "payment"], changed["edges"])
        self.assertNotIn(["http", "gateway", "catalog"], changed["edges"])
        result = reconcile(changed, observed(self.calls, self.raw, self.targets, WINDOW), REGISTRY, store.GRAPH)
        self.assertIn("configuration: unexpected http gateway -> payment", result["problems"])

    def test_service_recreated_under_the_same_name(self):
        items = objects()
        ids = {(o["kind"], o["metadata"]["name"]): o["metadata"]["uid"] for o in items
               if o["kind"] in {"Service", "Deployment", "StatefulSet"}}
        find(items, "Service", "payment")["metadata"]["uid"] = "new-service"
        result = evidence._configuration(items, UID, {"objects": ids})
        self.assertEqual(result["problems"], ["workload or Service replaced: payment"])

    def test_ownership_selector_and_duplicate_inputs(self):
        items = objects()
        env = find(items, "Deployment", "order")["spec"]["template"]["spec"]["containers"][0]["env"]
        pg = next(e for e in env if e["name"] == "PGHOST")
        pg["value"] = "catalog-db.bfd-store"
        self.assertIn("order does not own catalog-db", config(items)["problems"])
        env.append(pg)
        with self.assertRaises(ValueError):
            config(items)
        items = objects()
        find(items, "Service", "payment")["spec"]["selector"] = {"lab-uid": UID}
        with self.assertRaises(ValueError):
            config(items)
        items = objects()
        find(items, "StatefulSet", "order-db")["metadata"]["labels"]["owner"] = "catalog"
        with self.assertRaises(ValueError):
            config(items)

    def test_get_only_cannot_establish_checkout(self):
        graph = self.graph(self.browse)
        self.assertFalse(graph["routes"]["checkout"])
        self.assertIn("checkout: missing http order -> payment", graph["problems"])
        self.assertIn("missing successful Gateway traffic for checkout", graph["problems"])

    def test_no_inference_from_shared_sql_edge(self):
        calls = deepcopy(self.calls)
        calls.remove(edge(calls, "checkout", "inventory", "inventory-db"))
        graph = self.graph(calls)
        self.assertIn("checkout: missing sql inventory -> inventory-db", graph["problems"])
        self.assertIn(["sql", "inventory", "inventory-db"], graph["routes"]["browse"])

    def test_historical_totals_failed_calls_and_unattributed_activity(self):
        for case in ("flat", "failed", "unattributed", "reset", "gap"):
            calls = deepcopy(self.calls)
            row = edge(calls, "checkout", "order", "payment")
            if case == "flat":
                for sample in row["values"]:
                    sample[1] = "99"
            elif case == "failed":
                row["metric"]["outcome"] = "500"
            elif case == "unattributed":
                row["metric"].pop("route")
            elif case == "reset":
                row["values"][4][1] = "10"
            else:
                del row["values"][4]
            with self.subTest(case=case):
                self.assertIn("checkout: missing http order -> payment", self.graph(calls)["problems"])

    def test_unexpected_and_nonbusiness_edges(self):
        extra = deepcopy(edge(self.calls, "browse", "gateway", "catalog"))
        extra["metric"]["target"] = "inventory"
        self.assertIn("browse: unexpected http gateway -> inventory", self.graph(self.calls+[extra])["problems"])
        extra["metric"]["operation"] = "readiness"
        self.assertFalse(self.graph(self.calls+[extra])["problems"])
        extra["metric"].update(job="k6", service="k6", operation="browse")
        self.assertFalse(self.graph(self.calls+[extra])["problems"])

    def test_duplicate_series_replaced_pod_and_missing_scrapes(self):
        row = deepcopy(edge(self.calls, "checkout", "order", "payment"))
        with self.assertRaises(ValueError):
            self.graph(self.calls+[row])
        row["metric"]["pod_uid"] = "replacement"
        with self.assertRaises(ValueError):
            self.graph(self.calls+[row])
        raw = deepcopy(self.raw)
        gateway = next(r for r in raw if r["metric"].get("role") == "gateway" and r["metric"]["__name__"] == "up")
        del gateway["values"][6]
        self.assertIn("incomplete scrape coverage for gateway", self.graph(self.calls, raw)["problems"])

    def test_verified_control_replay_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(rr, "ROOT", Path(tmp).resolve()), redirect_stdout(io.StringIO()):
            digest = create_archive(rr.ROOT, self.calls)
            self.assertEqual(cli.freeze(archive.RUN, digest), 0)
            path = rr.ROOT / "runs/graphs" / (archive.RUN+".json")
            frozen = path.read_bytes()
            graph = json.loads(frozen)
            self.assertEqual(graph["archive_sha256"], digest)
            self.assertEqual(graph["edges"], self.config["edges"])
            self.assertEqual(cli.freeze(archive.RUN, digest, sha256(frozen).hexdigest()), 0)
            with self.assertRaises(FileExistsError):
                cli.freeze(archive.RUN, digest)
            with self.assertRaises(CheckError):
                cli.freeze(archive.RUN, digest, "0"*64)
            with self.assertRaises(CheckError):
                cli.freeze(archive.RUN, "0"*64)
            self.assertEqual(path.read_bytes(), frozen)

    def test_reject_incomplete_graph_or_failed_control(self):
        for calls, late in ((self.browse, False), (self.calls, True)):
            with tempfile.TemporaryDirectory() as tmp, patch.object(rr, "ROOT", Path(tmp).resolve()), \
                    redirect_stdout(io.StringIO()):
                digest = create_archive(rr.ROOT, calls, late=late)
                self.assertEqual(cli.freeze(archive.RUN, digest), 2)
                self.assertFalse((rr.ROOT / "runs/graphs").exists())


if __name__ == "__main__":
    unittest.main()
