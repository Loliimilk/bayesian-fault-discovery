"""Check Kind service manifests, identity checks and all six HTTP handlers offline."""
from contextlib import ExitStack
from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "apps/store")]
import catalog
import gateway
import inventory
import order
import payment
import pricing
from check_compose import listing
from http_helpers import listening, result
import kind_services as services
import kind_store as store
from test_kind_databases import resources, UID
from trial_store import baseline


REV = "a" * 40


def parent(uid):
    return [{"controller": True, "uid": uid}]


def objects():
    items = resources()
    for i, name in enumerate(services.ROLES):
        dep = services.deployment(UID, name, REV)
        svc = services.service(UID, name)
        svc["spec"]["clusterIP"] = f"10.96.0.{i + 1}"
        svc["metadata"]["uid"] = "svc-" + name
        dep["metadata"]["uid"] = "dep-" + name
        dep["status"] = {"readyReplicas": 1}
        rs = {"kind": "ReplicaSet", "metadata": {"uid": "rs-" + name, "namespace": "bfd-store",
                                                "ownerReferences": parent("dep-" + name)}}
        pod = deepcopy(dep["spec"]["template"])
        ip = f"10.0.1.{i + 1}"
        pod.update(kind="Pod", status={"podIP": ip, "conditions": [{"type": "Ready", "status": "True"}]})
        pod["metadata"].update(uid="pod-" + name, namespace="bfd-store", name=name + "-abc",
                               ownerReferences=parent("rs-" + name))
        endpoint = {"addresses": [ip], "conditions": {"ready": True},
                    "targetRef": {"kind": "Pod", "name": name + "-abc", "uid": "pod-" + name}}
        part = {"kind": "EndpointSlice", "endpoints": [endpoint], "ports": [{"port": 8080, "protocol": "TCP"}],
                "metadata": {"namespace": "bfd-store", "ownerReferences": parent("svc-" + name),
                             "labels": {"kubernetes.io/service-name": name}}}
        items.extend([dep, svc, rs, pod, part])
    for pod in (o for o in items if o["kind"] == "Pod"):
        name = pod["spec"]["containers"][0]["name"]
        pod["status"].update(phase="Running", containerStatuses=[
            {"ready": True, "name": name, "imageID": "image-" + name,
             "containerID": "runtime-" + pod["metadata"]["uid"], "restartCount": 0}])
    return items


def find(items, kind, name):
    return next(x for x in items if x["kind"] == kind and x["metadata"].get("name") == name)


class ManifestTests(unittest.TestCase):
    def test_links_match_compose(self):
        docs = services.manifests(UID, REV)
        self.assertEqual([o["kind"] for o in docs], ["Service"] * 6 + ["Deployment"] * 6)
        for name in services.ROLES:
            spec = find(docs, "Deployment", name)["spec"]
            self.assertEqual(spec["replicas"], 1)
            svc = find(docs, "Service", name)["spec"]
            self.assertEqual(svc["selector"], spec["template"]["metadata"]["labels"])
            self.assertEqual([p["port"] for p in svc["ports"]], [8080])
            pod = spec["template"]["spec"]
            self.assertFalse(pod["automountServiceAccountToken"])
            container, = pod["containers"]
            env = {v["name"]: v["value"] for v in container["env"]}
            self.assertEqual(container["image"], f"bfd-{name}:{REV}")
            self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])
            for key in ("limits", "requests"):
                self.assertEqual(set(container["resources"][key]), {"cpu", "memory"})
            if name == "gateway":
                self.assertNotIn("volumes", pod)
                self.assertFalse(any(k.startswith("PG") for k in env))
            else:
                self.assertEqual(env.pop("PGHOST"), name + "-db")
                self.assertEqual(env.pop("PGDATABASE"), name)
                self.assertEqual(pod["volumes"][0]["secret"]["secretName"], name + "-db-app")
            self.assertEqual(env, {k.upper() + "_HOST": k for k in services.UPSTREAM.get(name, ())})

    def test_exact_target_map(self):
        targets = services.inventory(objects(), UID, REV)
        self.assertEqual(set(targets), services.TARGETS)
        self.assertEqual(len({t["uid"] for t in targets.values()}), 11)
        self.assertTrue(all(t["image_id"] and t["container_id"] for t in targets.values()))

    def test_no_extra_routes(self):
        for kind in ("Service", "Ingress"):
            items = objects()
            items.append({"kind": kind, "metadata": {"namespace": "bfd-store", "name": "extra"}, "spec": {}})
            with self.assertRaises(store.CheckError):
                services.inventory(items, UID, REV)
        for key, value in [("type", "NodePort"), ("externalIPs", ["127.0.0.1"]), ("ports", [])]:
            items = objects()
            find(items, "Service", "catalog")["spec"][key] = value
            with self.assertRaises(store.CheckError):
                services.inventory(items, UID, REV)

    def test_wrong_binding_and_host_access(self):
        for change in ("secret", "env", "host", "sidecar", "privileged", "image", "probe"):
            items = objects()
            spec = find(items, "Pod", "order-abc")["spec"]
            c = spec["containers"][0]
            if change == "secret":
                spec["volumes"][0]["secret"]["secretName"] = "payment-db-app"
            elif change == "env":
                c["env"].append({"name": "PGHOST", "value": "payment-db"})
            elif change == "host":
                spec["hostNetwork"] = True
            elif change == "sidecar":
                spec["containers"].append({"name": "extra"})
            elif change == "privileged":
                c["securityContext"]["privileged"] = True
            elif change == "image":
                c["image"] = "other"
            else:
                c["readinessProbe"]["httpGet"]["port"] = 8080
            with self.subTest(change=change), self.assertRaises(store.CheckError):
                services.inventory(items, UID, REV)

    def test_controller_endpoint_and_readiness(self):
        for change in ("controller", "endpoint", "ready", "uid", "image"):
            items = objects()
            pod = find(items, "Pod", "gateway-abc")
            if change == "controller":
                pod["metadata"]["ownerReferences"] = parent("wrong")
            elif change == "endpoint":
                part = next(p for p in items if p["kind"] == "EndpointSlice"
                            and p["metadata"]["labels"]["kubernetes.io/service-name"] == "gateway")
                part["endpoints"][0]["targetRef"]["uid"] = "other"
            elif change == "ready":
                pod["status"]["containerStatuses"][0]["ready"] = False
            elif change == "uid":
                pod["metadata"]["uid"] = "changed"
            else:
                pod["status"]["containerStatuses"][0]["imageID"] = ""
            with self.subTest(change=change), self.assertRaises(store.CheckError):
                services.inventory(items, UID, REV)


class RunnerTests(unittest.TestCase):
    def test_install_will_not_overwrite(self):
        runner = store.Store(Mock(), UID, REV, ROOT)
        runner.objects = Mock(return_value=objects())
        with patch.object(store, "load_image") as load, self.assertRaises(store.CheckError):
            runner.install()
        load.assert_not_called()

    def test_install_checks_database_map_before_creating_services(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(store, "load_image") as load:
            runner = store.Store(Mock(), UID, REV, Path(tmp))
            databases = resources()
            for item in databases:
                if item["kind"] == "Pod":
                    item["status"]["phase"] = "Running"
            runner.objects = Mock(return_value=databases)
            runner.guard = Mock()
            runner.wait_ready = Mock()
            runner.db = Mock(image="bfd-db-tools:" + REV)
            runner.db.check.return_value = {}
            runner.install()
            self.assertEqual([call.args[1] for call in load.call_args_list], ["kind-db", *services.ROLES])
            self.assertEqual([c.args[0] for c in runner.db.create.call_args_list], services.manifests(UID, REV))
            runner.wait_ready.assert_called_once()

    def test_journal_requires_exactly_one_matching_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = store.Store(Mock(), UID, REV, Path(tmp))
            counts = {"confirmed": 1, "failed": 0, "pending": 0, "checking": 0}
            data = {"order": {"owner": "order", "counts": counts, "digest": "a" * 64},
                    "payment": {"owner": "payment", "counts": {"authorized": 1}, "digest": "a" * 64}}
            runner.run_in = Mock(side_effect=lambda targets, name, script: json.dumps(data[name]))
            runner.journals({}, "ok", 1)
            self.assertEqual(runner.run_in.call_count, 4)
            data["payment"]["digest"] = "b" * 64
            with self.assertRaises(store.CheckError):
                runner.journals({}, "bad", 1)

    def test_order_requires_confirmation(self):
        with patch.object(sys, "argv", ["kind_store", "accept", "--context", "default"]), \
                patch("sys.stderr"), patch.object(store, "locked_lab") as lock, \
                self.assertRaises(SystemExit) as exc:
            store.main()
        self.assertEqual(exc.exception.code, 2)
        lock.assert_not_called()

    def test_forward_cleanup_even_when_client_fails(self):
        lab = Mock(kubectl=["kubectl", "--kubeconfig", "private"])
        with patch.object(store.subprocess, "Popen") as start, patch.object(store.selectors, "DefaultSelector"):
            proc = start.return_value.__enter__.return_value
            proc.stdout.readline.return_value = b"Forwarding from 127.0.0.1:34567 -> 8080\n"
            proc.poll.return_value = None
            with self.assertRaisesRegex(ValueError, "client"):
                with store.forward(lab) as binding:
                    self.assertEqual(binding, "127.0.0.1:34567")
                    raise ValueError("client")
            self.assertEqual(start.call_args.args[0][-4:], ["--address", "127.0.0.1", "service/gateway", ":8080"])
            proc.terminate.assert_called_once()

    def test_compose_reference_checks_all_five_snapshots_and_prices(self):
        expected, manifest = baseline()
        hashes = {key: entry["sha256"] for key, entry in manifest["owners"].items()}
        receipt = {"order_id": "other-id", "status": "confirmed", "currency": "USD",
                   "subtotal_cents": 69999, "shipping_cents": 0, "total_cents": 69999}
        order_event = {"key": "same", "path": "/api/orders", "method": "POST", "status": 201,
                       "body": json.dumps(receipt), "request": json.dumps(manifest["checkout"])}
        products = listing(expected, "seattle")
        browse = {"path": "/api/products?city_id=seattle", "method": "GET", "status": 200,
                  "body": json.dumps(products)}
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            store.save(d / "initial.json", {"project": "demo", "hashes": hashes})
            store.save(d / "complete.json", {"project": "demo", "requests": 16})
            store.save(d / "04-baseline.json", browse)
            for name in ("01-original.json", "02-replay.json"):
                store.save(d / name, order_event)
            self.assertNotIn("order_id", store.reference(d)["receipt"])
            products[-1]["price_cents"] += 1
            browse["body"] = json.dumps(products)
            (d / "04-baseline.json").write_text(json.dumps(browse))
            with self.assertRaisesRegex(store.CheckError, "listing"):
                store.reference(d)

    def test_six_http_handlers_with_fixture_database_responses(self):
        expected, _ = baseline()
        products = listing(expected, "seattle")
        units = {r["id"]: r["available_units"] for r in products}
        prices = expected["pricing"]["prices"]
        journal = Mock()
        journal.claim.return_value = ("order-123", None)

        def confirm(key, order_id, auth, quote):
            journal.claim.return_value = (order_id, (201, order.confirmation(order_id, quote)))

        journal.confirm.side_effect = confirm
        inventory_db, pricing_db, catalog_db, payment_db = [MagicMock() for _ in range(4)]
        catalog_db.return_value.__enter__.return_value.execute.return_value = result([
            {k: v for k, v in row.items() if k != "sort_order"} for row in expected["catalog"]["products"]])
        pricing_db.return_value.__enter__.return_value.execute.side_effect = lambda sql, params: result([
            row for row in prices if row["product_id"] in params[0]])
        inventory_db.return_value.__enter__.return_value.execute.side_effect = lambda sql, params: (
            result([True]) if len(params) == 1 else result([
                {"product_id": sku, "available_units": units[sku], "complete": True} for sku in params[1]]))
        payment_db.return_value.__enter__.return_value.execute.side_effect = [
            result([{"acquired": True}]), result([]), result([{
                "order_id": "order-123", "authorization_id": "auth-123", "status": "authorized",
                "amount_cents": 69999, "currency": "USD"}])]
        with ExitStack() as stack:
            def listen(routes):
                return stack.enter_context(listening(routes))

            stock = listen(inventory.routes(inventory_db))
            price = listen(pricing.routes(pricing_db))
            pay = listen(payment.routes(payment_db))
            browse = listen(catalog.routes(catalog_db, stock, price))
            checkout = listen(order.routes(journal, stock, price, pay))
            host, port = listen(gateway.routes(browse, checkout))
            folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            receipt = store.exercise(f"{host}:{port}", folder)
            self.assertEqual(receipt["total_cents"], 69999)
            self.assertEqual(journal.claim.call_count, 2)
            journal.confirm.assert_called_once()
            payment_db.assert_called_once()
            self.assertTrue((folder / "checkout-intent.json").exists())


if __name__ == "__main__":
    unittest.main()
