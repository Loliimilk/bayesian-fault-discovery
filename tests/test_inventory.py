"""Check Inventory over loopback with a simulated database and no external dependencies."""
from contextlib import ExitStack, contextmanager, nullcontext
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sys
from threading import Thread
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps/store"))
from http_service import handler_for, management_routes
import inventory


EXAMPLES = json.loads((ROOT / "contracts/http.json").read_text(encoding="utf-8"))["routes"]


@contextmanager
def listening(routes):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler_for(routes)) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield server.server_address
        finally:
            server.shutdown()
            thread.join()


def request(address, path, body=None, mime="application/json"):
    client = HTTPConnection(*address, timeout=3)
    if isinstance(body, dict):
        body = json.dumps(body).encode()
    try:
        client.request("GET" if body is None else "POST", path, body, {"Content-Type": mime})
        response = client.getresponse()
        raw = response.read()
        return response.status, json.loads(raw) if response.headers.get_content_type() == "application/json" else raw
    finally:
        client.close()


def result(rows):
    cursor = Mock()
    cursor.fetchone.return_value = rows[0] if rows else None
    cursor.fetchall.return_value = rows
    return cursor


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.db = Mock()
        self.connect = Mock(return_value=nullcontext(self.db))
        self.servers = ExitStack()
        self.addCleanup(self.servers.close)
        self.address = self.servers.enter_context(listening(inventory.routes(self.connect)))

    def test_city_and_store_examples(self):
        cities, stores = EXAMPLES["cities"], EXAMPLES["stores"]
        self.db.execute.side_effect = [result(cities["response"]), result([1]), result(stores["response"])]
        for example in (cities, stores):
            self.assertEqual(request(self.address, example["path"]), (200, example["response"]))

    def test_one_or_many_products_use_the_same_batch_query(self):
        for name in ("order_availability", "catalog_availability"):
            example = EXAMPLES[name]
            rows = [{**item, "complete": True} for item in example["response"]]
            self.db.execute.side_effect = [result([1]), result(rows)]
            self.assertEqual(request(self.address, example["path"], example["request"]),
                             (200, example["response"]))
            self.assertEqual(self.db.execute.call_args.args[1], ("seattle", example["request"]["product_ids"]))

    def test_zero_is_valid_but_missing_stock_is_not(self):
        sample = EXAMPLES["order_availability"]
        zero = {"product_id": "summit-x", "available_units": 0}
        for complete in (True, False):
            self.db.execute.side_effect = [result([1]), result([{**zero, "complete": complete}])]
            status, body = request(self.address, sample["path"], sample["request"])
            if complete:
                self.assertEqual((status, body), (200, [zero]))
            else:
                self.assertEqual((status, body["error"]["code"]), (503, "dependency_unavailable"))

    def test_unknown_city_and_partial_batch_are_distinct(self):
        sample = EXAMPLES["catalog_availability"]
        self.db.execute.side_effect = [result([]), result([1]), result([sample["response"][0]])]
        for code in ("unknown_city", "unknown_product"):
            status, body = request(self.address, sample["path"], sample["request"])
            self.assertEqual((status, body["error"]["code"]), (404, code))

    def test_invalid_queries_never_open_a_connection(self):
        for url in ("/api/cities?city_id=seattle", "/api/stores", "/api/stores?city_id=",
                    "/api/stores?city_id=a&city_id=b", "/api/stores?city_id=New%20York"):
            self.assertEqual(request(self.address, url)[0], 400)
        self.connect.assert_not_called()

    def test_batch_limits_and_types(self):
        for ids in ([], ["x", "x"], ["x", None], [True], [{}], "x", ["a" * 65], list(map(str, range(81)))):
            body = {"city_id": "seattle", "product_ids": ids}
            status, error = request(self.address, "/internal/availability", body)
            self.assertEqual((status, error["error"]["code"]), (400, "invalid_request"))
        self.connect.assert_not_called()

    def test_bad_json_and_extra_fields(self):
        for body in (b"{", b"\xff", b"[]", b"x" * 16385,
                     b'{"city_id":"a","city_id":"b","product_ids":["x"]}',
                     {"city_id": "a", "product_ids": ["x"], "quantity": 0}):
            self.assertEqual(request(self.address, "/internal/availability", body)[0], 400)
        sample = EXAMPLES["order_availability"]
        self.assertEqual(request(self.address, sample["path"], sample["request"], "text/plain")[0], 400)
        self.connect.assert_not_called()

    def test_management_port_and_database_outage(self):
        self.connect.side_effect = inventory.unavailable()
        with patch.object(inventory, "inventory_db", self.connect):
            admin = self.servers.enter_context(listening(management_routes("inventory", inventory.ready)))
            self.assertEqual(request(admin, "/healthz")[0], 200)
            self.assertIn(b"store_service_info", request(admin, "/metrics")[1])
            self.assertEqual(request(admin, "/api/cities")[0], 404)
            self.assertEqual(request(self.address, "/readyz")[0], 404)
            self.connect.assert_not_called()
            self.assertEqual(request(admin, "/readyz")[0], 503)
            self.assertEqual(request(self.address, "/api/cities")[0], 503)


if __name__ == "__main__":
    unittest.main()
