"""Exercise store telemetry over loopback HTTP with synthetic database results."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from email.message import Message
from http.client import HTTPConnection
import json
from pathlib import Path
import re
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "apps/store")]
import catalog
from check_compose import check_receipt, listing
from check_stack import FILES
import downstream
import gateway
from http_helpers import listening, request, result
from http_service import ApiError, management_routes
import inventory
import order
import payment
import pricing
import service_db
import store_metrics as sm
from trial_store import baseline


GRAPH = json.loads((ROOT / "tests/fixtures/store-11-v1.graph.json").read_bytes())


class Canceled(Exception):
    pass


@contextmanager
def driver(connect):
    errors = SimpleNamespace(QueryCanceled=Canceled, UndefinedTable=LookupError, InsufficientPrivilege=PermissionError)
    modules = {"psycopg": SimpleNamespace(errors=errors, OperationalError=ConnectionError),
               "psycopg.rows": SimpleNamespace(dict_row=object()), "database": SimpleNamespace(connect=connect)}
    env = SimpleNamespace(environ={"PGHOST": "unused", "PGDATABASE": "unused"})
    with patch.dict(sys.modules, modules), patch.object(service_db, "os", env):
        yield


def fixture_connection(data):
    """Keep the real application_db, OrderJournal and payment authorization code."""
    items = listing(data, "seattle")
    units = {item["id"]: item["available_units"] for item in items}

    def execute(statement, params=()):
        if "FROM products" in statement:
            return result([{k: v for k, v in p.items() if k != "sort_order"} for p in data["catalog"]["products"]])
        if "FROM cities" in statement:
            return result([True])
        if "FROM product_ids" in statement:
            return result([{"product_id": sku, "available_units": units[sku], "complete": True}
                           for sku in params[1]])
        if "FROM prices" in statement:
            return result([p for p in data["pricing"]["prices"] if p["product_id"] in params[0]])
        if "INSERT INTO orders" in statement:
            return result([{"order_id": params[1]}])
        if "UPDATE orders" in statement:
            return SimpleNamespace(rowcount=1)
        if "pg_try_advisory" in statement:
            return result([{"acquired": True}])
        if "FROM authorizations" in statement:
            return result([])
        if "INSERT INTO authorizations" in statement:
            return result([{"order_id": params[2], "amount_cents": params[3], "currency": params[4],
                            "authorization_id": params[5], "status": "authorized"}])
        raise AssertionError("Unexpected SQL")

    def connect(**kwargs):
        connection = MagicMock()
        connection.__enter__.return_value.execute.side_effect = execute
        return connection

    return connect


def samples(raw, name):
    return {line.split(" ", 1)[0]: int(line.split(" ", 1)[1]) for line in raw.decode().splitlines()
            if line.startswith(name + "{")}


def capture():
    data, manifest = baseline()
    registries = {name: sm.Metrics(name) for name in sm.SERVICES}
    with ExitStack() as stack:
        stack.enter_context(driver(fixture_connection(data)))

        def api(name, routes):
            return stack.enter_context(listening(routes, registries[name]))

        stock = api("inventory", inventory.routes(inventory.inventory_db))
        price = api("pricing", pricing.routes(pricing.pricing_db))
        pay = api("payment", payment.routes(payment.payment_db))
        browse = api("catalog", catalog.routes(catalog.catalog_db, stock, price))
        checkout = api("order", order.routes(order.OrderJournal(order.order_db), stock, price, pay))
        address = api("gateway", gateway.routes(browse, checkout))
        admins = {name: stack.enter_context(listening(management_routes(name, lambda: True, registry)))
                  for name, registry in registries.items()}

        def scrape(expected):
            # A client can receive the final bytes before the handler records the write.
            deadline = time.monotonic() + 3
            while True:
                snapshots = {name: request(addr, "/metrics")[1] for name, addr in admins.items()}
                if sum(sum(samples(raw, "store_http_requests_total").values())
                       for raw in snapshots.values()) == expected:
                    return snapshots
                if time.monotonic() > deadline:
                    raise AssertionError("Incomplete HTTP counts")
                time.sleep(0.01)

        status, rows = request(address, "/api/products?city_id=seattle")
        if status != 200 or rows != listing(data, "seattle"):
            raise AssertionError("Invalid fixture listing")
        first = scrape(4)
        key = "test-order-" + uuid4().hex
        client = HTTPConnection(*address, timeout=5)
        try:
            client.request("POST", "/api/orders", json.dumps(manifest["checkout"]),
                           {"Idempotency-Key": key, "Content-Type": "application/json"})
            with client.getresponse() as response:
                if response.status != 201:
                    raise AssertionError("Invalid fixture checkout")
                check_receipt(json.load(response))
        finally:
            client.close()
        both = scrape(9)
        if request(address, "/api/products?city_id=seattle") != (200, rows):
            raise AssertionError("Repeated listing changed")
        return first, both, scrape(13)


def dependency_counts(snapshots):
    counts = {}
    for service, raw in snapshots.items():
        for key, value in samples(raw, "store_dependency_requests_total").items():
            labels = dict(re.findall(r'(\w+)="([^"]*)"', key))
            if labels["service"] != service or labels["outcome"] not in {"200", "201", "ok"}:
                raise AssertionError("Unexpected dependency outcome")
            edge = (labels["protocol"], service, labels["target"])
            counts[edge] = counts.get(edge, 0) + value
    return counts


class StoreMetricsTests(unittest.TestCase):
    def test_graph_from_two_operations_and_stable_repeat(self):
        first, both, repeat = capture()
        counts = dependency_counts(first)
        combined = dependency_counts(both)
        for route, edges in (("browse", counts.keys()), ("checkout", {
                k for k in combined if combined[k] > counts.get(k, 0)})):
            expected = {(protocol, *edge) for protocol, pairs in GRAPH[route].items() for edge in pairs}
            self.assertEqual(expected, set(edges))
        self.assertEqual(len(combined), 12)
        self.assertEqual(combined["sql", "order", "order-db"], 3)
        self.assertEqual(sum(combined.values()), 16)
        for name, raw in both.items():
            self.assertIn(b"store_process_cpu_seconds_total", raw)
            self.assertIn("store_metrics.py", FILES[name])
            for marker in (b"seattle", b"test-order-", b"summit-x", b"/api/", b"/internal/"):
                self.assertNotIn(marker, raw)
            for family in ("http", "dependency"):
                metric = f"store_{family}_requests_total"
                self.assertEqual(samples(raw, metric).keys(), samples(repeat[name], metric).keys())
        self.assertEqual(dependency_counts(repeat), {k: v + counts.get(k, 0) for k, v in combined.items()})
        self.assertEqual(samples(repeat["gateway"], "store_http_requests_total")[
            'store_http_requests_total{service="gateway",operation="browse",outcome="200"}'], 2)

    def test_exact_bucket_boundary_and_sum(self):
        metrics = sm.Metrics("gateway")
        with patch.object(sm, "perf_counter_ns", side_effect=[0, 500000000, 0, 500000001]):
            for _ in range(2):
                with metrics.request("GET", "/api/products") as event:
                    event.response(200)
        values = metrics.render()
        buckets = samples(values, "store_http_request_duration_seconds_bucket")
        self.assertEqual(next(v for k, v in buckets.items() if 'le="0.5"' in k), 1)
        self.assertEqual(list(buckets.values()), sorted(buckets.values()))
        self.assertEqual(next(v for k, v in buckets.items() if 'le="+Inf"' in k), 2)
        self.assertEqual(sum(samples(values, "store_http_request_duration_seconds_count").values()), 2)
        self.assertIn(b"} 1.000000001\n", values)

    def test_concurrent_counts_and_context_cleanup(self):
        metrics = sm.Metrics("catalog")

        def once(i):
            with metrics.request("GET", "/api/products?city_id=" + str(i)) as event:
                with sm.dependency("http", "Pricing") as call:
                    call.response(200)
                event.response(200)
            with sm.dependency("sql", "catalog"):
                pass

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(once, range(400)))
        raw = metrics.render()
        for family in ("http", "dependency"):
            self.assertEqual(list(samples(raw, f"store_{family}_requests_total").values()), [400])
        self.assertNotIn(b"catalog-db", raw)

    def test_management_checks_never_create_graph_edges(self):
        metrics = sm.Metrics("pricing")
        db = MagicMock()
        with driver(lambda **kw: db), listening(management_routes(
                "pricing", lambda: service_db.database_ready(pricing.pricing_db), metrics)) as addr:
            self.assertEqual(request(addr, "/readyz")[0], 200)
            self.assertEqual(request(addr, "/healthz")[0], 200)
            for _ in range(2):
                raw = request(addr, "/metrics")[1]
                self.assertFalse(samples(raw, "store_http_requests_total"))
                self.assertFalse(samples(raw, "store_dependency_requests_total"))
        db.__enter__.assert_called_once()

    def test_transport_timeout_and_remote_http_failure_are_distinct(self):
        metrics = sm.Metrics("catalog")
        with metrics.request("GET", "/api/products"), \
                patch.object(downstream, "HTTPConnection") as factory:
            connection = factory.return_value
            for error in (TimeoutError(), ConnectionError()):
                connection.request.side_effect = error
                with self.assertRaises(ApiError):
                    downstream.exchange("Pricing", ("private-host", 8080), "/private-path")
            connection.request.side_effect = None
            response = connection.getresponse.return_value.__enter__.return_value
            response.status = 504
            response.headers.get_content_type.return_value = "application/json"
            response.read.return_value = b"{}"
            downstream.exchange("Pricing", ("private-host", 8080), "/private-path")
        raw = metrics.render()
        self.assertEqual(len(samples(raw, "store_dependency_requests_total")), 3)
        for value in (b"timeout", b"error", b"504"):
            self.assertIn(b'outcome="' + value + b'",protocol="http"', raw)
        self.assertNotIn(b"private", raw)

    def test_sql_failure_and_cancellation(self):
        metrics = sm.Metrics("pricing")
        with metrics.request("POST", "/internal/quotes"):
            for error, status in [(Canceled(), 504), (ConnectionError(), 503)]:
                with driver(Mock(side_effect=error)), self.assertRaises(ApiError) as caught:
                    with pricing.pricing_db():
                        self.fail("Failed DB connection must not yield")
                self.assertEqual(caught.exception.status, status)
            with driver(lambda **kw: MagicMock()), self.assertRaises(ApiError):
                with pricing.pricing_db():
                    raise ApiError(404, "missing", "unknown")
        raw = metrics.render()
        for label in ("canceled", "error", "aborted"):
            self.assertIn(f'outcome="{label}",protocol="sql",target="pricing-db"'.encode(), raw)

    def test_unmatched_routes_and_query_values_are_bounded(self):
        metrics = sm.Metrics("gateway")
        with listening({}, metrics) as api:
            for i in range(12):
                self.assertEqual(request(api, f"/secret-{i}?key=customer-{i}")[0], 404)
        raw = metrics.render()
        self.assertNotIn(b"secret", raw)
        self.assertNotIn(b"customer", raw)
        self.assertEqual(list(samples(raw, "store_http_requests_total").values()), [12])

    def test_only_bounded_routes_propagate(self):
        with sm.Metrics("gateway").request("GET", "/api/products", ["checkout"]):
            self.assertEqual(sm.route_headers(), {sm.ROUTE_HEADER: "browse"})
        for headers in (["unknown"], ["browse", "checkout"], []):
            with sm.Metrics("inventory").request("POST", "/internal/availability", headers):
                self.assertEqual(sm.route_headers(), {})
        self.assertEqual(sm.route_headers(), {})

    def test_handler_error_and_interrupted_delivery(self):
        metrics = sm.Metrics("catalog")
        routes = {("GET", "/api/products"): Mock(side_effect=RuntimeError("private message"))}
        with patch("builtins.print"), listening(routes, metrics) as api:
            self.assertEqual(request(api, "/api/products")[0], 500)
        from http_service import handler_for
        handler = object.__new__(handler_for({}, metrics))
        handler.command, handler.path = "GET", "/api/products"
        handler.headers = Message()
        handler.dispatch = Mock(return_value=(200, []))
        handler.send_response = Mock(side_effect=BrokenPipeError)
        handler.respond()
        raw = metrics.render()
        self.assertIn(b'outcome="500"', raw)
        self.assertIn(b'outcome="write_error"', raw)
        self.assertNotIn(b"private message", raw)

    def test_process_memory_units_and_unavailable_data(self):
        metrics = sm.Metrics("order")
        with patch.object(Path, "read_text", return_value="500 42 100"), \
                patch.object(sm.os, "sysconf", return_value=4096, create=True):
            self.assertIn(b'store_process_resident_memory_bytes{service="order"} 172032', metrics.render())
        with patch.object(Path, "read_text", side_effect=OSError):
            self.assertNotIn(b"resident_memory", metrics.render())


if __name__ == "__main__":
    unittest.main()
