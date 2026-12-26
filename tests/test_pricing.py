"""Verify USD amounts and reject untrusted input before a database call."""
from contextlib import ExitStack, nullcontext
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps/store"))
from http_helpers import listening, request, result
from http_service import ApiError
import pricing


EXAMPLES = json.loads((ROOT / "contracts/http.json").read_text(encoding="utf-8"))["routes"]
PRICES = "/internal/prices"
QUOTES = "/internal/quotes"


def line(sku, quantity):
    return {"product_id": sku, "quantity": quantity}


class PricingTests(unittest.TestCase):
    def setUp(self):
        self.db = Mock()
        self.connect = Mock(return_value=nullcontext(self.db))
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.address = stack.enter_context(listening(pricing.routes(self.connect)))

    def rows(self, *values):
        self.db.execute.return_value = result(list(values))

    def test_batch_uses_one_query_and_matches_by_id(self):
        example = EXAMPLES["prices"]
        self.rows(*reversed(example["response"]))
        self.assertEqual(request(self.address, PRICES, example["request"]), (200, example["response"]))
        self.assertEqual(self.db.execute.call_count, 1)
        self.assertEqual(self.db.execute.call_args.args[1], (example["request"]["product_ids"],))

    def test_contract_quote_uses_current_price(self):
        example = EXAMPLES["quote"]
        self.rows(EXAMPLES["prices"]["response"][0])
        self.assertEqual(request(self.address, QUOTES, example["request"]), (200, example["response"]))

    def test_shipping_boundary_and_exact_cents(self):
        cases = [(4999, 1, 599, 5598), (5000, 1, 0, 5000), (5001, 1, 0, 5001),
                 (2500, 2, 0, 5000), (69999, 2, 0, 139998), (101, 99, 0, 9999)]
        for price, qty, shipping, total in cases:
            with self.subTest(price=price, quantity=qty):
                self.rows({"product_id": "sku", "price_cents": price, "list_price_cents": price + 100})
                status, quote = request(self.address, QUOTES, {"items": [line("sku", qty)]})
                self.assertEqual(status, 200)
                self.assertEqual(quote, {"currency": "USD", "subtotal_cents": price * qty,
                                         "shipping_cents": shipping, "total_cents": total})
                for key in ("subtotal_cents", "shipping_cents", "total_cents"):
                    self.assertIs(type(quote[key]), int)

    def test_shipping_is_computed_once_for_the_whole_cart(self):
        for amount, total in ((999, 5598), (1000, 5000)):
            self.rows({"product_id": "b", "price_cents": amount, "list_price_cents": 1500},
                      {"product_id": "a", "price_cents": 2000, "list_price_cents": 2200})
            status, quote = request(self.address, QUOTES, {"items": [line("a", 2), line("b", 1)]})
            self.assertEqual((status, quote["total_cents"]), (200, total))
        self.assertEqual(self.db.execute.call_count, 2)

    def test_unknown_id_rejects_the_whole_batch_or_cart(self):
        self.rows(EXAMPLES["prices"]["response"][0])
        for path, body in [(PRICES, {"product_ids": ["summit-x", "missing"]}),
                           (QUOTES, {"items": [line("summit-x", 1), line("missing", 1)]})]:
            status, error = request(self.address, path, body)
            self.assertEqual((status, error["error"]["code"]), (404, "unknown_product"))
            self.assertEqual(set(error), {"error"})

    def test_reject_invalid_quantities_including_boolean_and_float(self):
        for qty in (0, -1, 100, True, False, 1.0, 1.2, "2", None, [], {}):
            with self.subTest(quantity=qty):
                status, body = request(self.address, QUOTES, {"items": [line("sku", qty)]})
                self.assertEqual((status, body["error"]["code"]), (400, "invalid_request"))
        self.connect.assert_not_called()

    def test_reject_client_prices_and_extra_fields(self):
        for field in ("price_cents", "list_price_cents", "total_cents", "shipping_cents", "currency"):
            for body in ({"items": [{**line("sku", 1), field: 1}]}, {"items": [line("sku", 1)], field: 1}):
                self.assertEqual(request(self.address, QUOTES, body)[0], 400)
        self.connect.assert_not_called()

    def test_reject_ambiguous_or_invalid_batches(self):
        for ids in ([], ["sku", "sku"], ["a", None], ["A"], ["a" * 65], list(map(str, range(81)))):
            self.assertEqual(request(self.address, PRICES, {"product_ids": ids})[0], 400)
            self.assertEqual(request(self.address, QUOTES, {"items": [line(s, 1) for s in ids]})[0], 400)
        for body in ({"items": ["a"]}, {"items": {}}, {}, {"items": [{"product_id": "a"}]}):
            self.assertEqual(request(self.address, QUOTES, body)[0], 400)
        self.assertEqual(request(self.address, PRICES + "?price=0", {"product_ids": ["a"]})[0], 400)
        self.connect.assert_not_called()

    def test_database_failure_never_returns_a_zero_price(self):
        for status, code in ((503, "dependency_unavailable"), (504, "dependency_timeout")):
            self.connect.side_effect = ApiError(status, code, "Unavailable")
            for path, body in [(PRICES, {"product_ids": ["sku"]}), (QUOTES, {"items": [line("sku", 1)]})]:
                actual, error = request(self.address, path, body)
                self.assertEqual((actual, set(error), error["error"]["code"]), (status, {"error"}, code))


if __name__ == "__main__":
    unittest.main()
