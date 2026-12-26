"""Exercise Catalog over HTTP with recording Inventory and Pricing endpoints."""
from contextlib import ExitStack
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps/store"))
import catalog
import downstream
import fixtures
from http_helpers import listening, request, result


BROWSE = "/api/products?city_id=seattle"
STORES = "/api/stores?city_id=seattle"
CITIES = "/api/cities"


class CatalogTests(unittest.TestCase):
    def setUp(self):
        tables = fixtures.generate()[0]
        self.products = tables["catalog"]["products"]
        self.ids = [r["id"] for r in self.products]
        self.stock = [{"product_id": sku, "available_units": i} for i, sku in enumerate(self.ids)]
        self.amounts = sorted(tables["pricing"]["prices"], key=lambda p: p["product_id"])
        self.responses = {"stock": (200, self.stock[::-1]), "prices": (200, self.amounts),
                          "cities": (200, [{"id": "seattle"}]), "stores": (200, [{"id": "sea-ballard"}])}
        self.calls = []
        self.db = MagicMock()
        self.db.__enter__.return_value.execute.return_value = result(self.products)

        def record(name):
            def handle(query, body):
                self.calls.append((name, query, body, self.db.__exit__.call_count))
                return self.responses[name]
            return handle

        stack = ExitStack()
        self.addCleanup(stack.close)
        inventory = stack.enter_context(listening({
            ("GET", CITIES): record("cities"),
            ("GET", "/api/stores"): record("stores"),
            ("POST", "/internal/availability"): record("stock"),
        }))
        pricing = stack.enter_context(listening({("POST", "/internal/prices"): record("prices")}))
        self.address = stack.enter_context(listening(catalog.routes(lambda: self.db, inventory, pricing)))

    def test_one_query_then_two_batches_joined_by_id(self):
        status, rows = request(self.address, BROWSE)
        self.assertEqual(status, 200)
        self.db.__enter__.return_value.execute.assert_called_once()
        self.assertEqual(self.calls, [
            ("stock", {}, {"city_id": "seattle", "product_ids": self.ids}, 1),
            ("prices", {}, {"product_ids": self.ids}, 1),
        ])
        self.assertEqual([r["id"] for r in rows], self.ids)
        prices = {p["product_id"]: p for p in self.amounts}
        for i, row in enumerate(rows):
            self.assertEqual(row["available_units"], i)
            self.assertEqual(row["price_cents"], prices[row["id"]]["price_cents"])
            self.assertEqual(row["list_price_cents"], prices[row["id"]]["list_price_cents"])
        prices[self.ids[0]]["price_cents"] = 123
        self.assertEqual(request(self.address, BROWSE)[1][0]["price_cents"], 123)
        self.assertEqual(len(self.calls), 4)

    def test_locations_only_use_inventory(self):
        self.assertEqual(request(self.address, CITIES), self.responses["cities"])
        self.assertEqual(request(self.address, STORES), self.responses["stores"])
        self.assertEqual(self.calls, [("cities", {}, None, 0), ("stores", {"city_id": ["seattle"]}, None, 0)])
        self.db.__enter__.assert_not_called()

    def test_location_errors_preserve_inventory_response(self):
        error = (503, {"error": {"code": "dependency_unavailable", "message": "A required service is unavailable."}})
        self.responses.update(cities=error, stores=error)
        self.assertEqual(request(self.address, CITIES), error)
        self.assertEqual(request(self.address, STORES), error)

    def test_invalid_queries_do_not_reach_dependencies(self):
        for path in (CITIES + "?extra=1", "/api/products", BROWSE + "&city_id=seattle",
                     STORES + "&extra=1", "/api/stores?city_id=", "/api/products?city_id=a%26b"):
            self.assertEqual(request(self.address, path)[0], 400)
        self.db.__enter__.assert_not_called()
        self.assertFalse(self.calls)

    def test_partial_catalog_stops_before_http(self):
        self.products.pop()
        self.assertEqual(request(self.address, BROWSE)[0], 503)
        self.assertFalse(self.calls)

    def test_unknown_city_stops_before_pricing(self):
        error = (404, {"error": {"code": "unknown_city", "message": "City not found."}})
        self.responses.update(stock=error, stores=error)
        self.assertEqual(request(self.address, BROWSE), error)
        self.assertEqual(request(self.address, STORES), error)
        self.assertEqual([c[0] for c in self.calls], ["stock", "stores"])

    def test_missing_duplicate_unexpected_and_invalid_rows(self):
        for name, changes in (
            ("stock", [{"available_units": x} for x in (-1, False, 1.5)]),
            ("prices", [{"price_cents": 0}, {"price_cents": True}, {"list_price_cents": 0},
                        {"list_price_cents": 100.5}]),
        ):
            original = self.responses[name]
            rows = original[1]
            bad = [rows[:-1], rows + rows[:1], rows[1:] + rows[1:2], [None] + rows[1:]]
            for change in changes + [{"product_id": "unknown"}, {"name": "unexpected"}]:
                bad.append([{**rows[0], **change}] + rows[1:])
            for batch in bad:
                self.calls.clear()
                self.responses[name] = (200, batch)
                status, body = request(self.address, BROWSE)
                self.assertEqual((status, body["error"]["code"]), (503, "dependency_unavailable"))
                self.assertEqual([c[0] for c in self.calls], ["stock"] if name == "stock" else ["stock", "prices"])
            self.responses[name] = original

    def test_bad_upstream_status_does_not_replace_prices(self):
        for status in (302, 404, 503):
            self.responses["prices"] = (status, {"error": {"code": "unknown_product", "message": "detail"}})
            self.assertEqual(request(self.address, BROWSE), (503, {"error": {
                "code": "dependency_unavailable", "message": "Pricing is unavailable."}}))

    def test_timeout_without_retry(self):
        with patch.object(downstream, "HTTPConnection") as connection:
            connection.return_value.getresponse.side_effect = TimeoutError
            status, body = request(self.address, BROWSE)
            self.assertEqual((status, body["error"]["code"]), (504, "dependency_timeout"))
            connection.return_value.request.assert_called_once()
            connection.return_value.close.assert_called_once()
        self.responses["prices"] = (504, {"error": {"code": "dependency_timeout", "message": "Timeout."}})
        self.assertEqual(request(self.address, BROWSE)[0], 504)
        self.assertEqual([c[0] for c in self.calls], ["stock", "prices"])


if __name__ == "__main__":
    unittest.main()
