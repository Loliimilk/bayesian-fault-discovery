"""Check checkout sequencing and failure boundaries with recording HTTP peers."""
from contextlib import ExitStack
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps/store"))
from http_helpers import listening, result
from http_service import ApiError, KeyedRoute
import order


EXAMPLES = json.loads((ROOT / "contracts/http.json").read_text(encoding="utf-8"))["routes"]
CHECKOUT = EXAMPLES["checkout"]
BODY = CHECKOUT["request"]
KEY = CHECKOUT["headers"]["Idempotency-Key"]
ORDER_ID = CHECKOUT["response"]["order_id"]


class OrderTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.calls = []
        self.journal = Mock()
        self.journal.claim.return_value = ORDER_ID, None
        self.journal.pending.side_effect = lambda *args: self.calls.append(("pending", *args))
        self.journal.confirm.side_effect = lambda *args: self.calls.append(("confirmed", *args))
        self.replies = {}

        def listen(name):
            example = EXAMPLES[name]
            self.replies[name] = (example["status"], example["response"])

            def handle(query, body, key=None):
                self.calls.append((name, body, key))
                return self.replies[name]

            handler = KeyedRoute(handle) if name == "authorize" else handle
            return stack.enter_context(listening({("POST", example["path"]): handler}))

        api = order.routes(self.journal, listen("order_availability"), listen("quote"), listen("authorize"))
        self.address = stack.enter_context(listening(api))

    def submit(self, body=BODY, key=KEY, path=CHECKOUT["path"]):
        client = HTTPConnection(*self.address, timeout=4)
        headers = {"Content-Type": "application/json"}
        if key is not None:
            headers["Idempotency-Key"] = key
        try:
            client.request("POST", path, json.dumps(body), headers)
            with client.getresponse() as response:
                return response.status, json.load(response)
        finally:
            client.close()

    def test_contract_payloads_original_key_and_call_order(self):
        self.assertEqual(self.submit(), (201, CHECKOUT["response"]))
        self.journal.claim.assert_called_once_with(KEY, BODY)
        self.assertEqual(self.calls, [
            ("order_availability", EXAMPLES["order_availability"]["request"], None),
            ("quote", EXAMPLES["quote"]["request"], None),
            ("pending", ORDER_ID, EXAMPLES["quote"]["response"]),
            ("authorize", EXAMPLES["authorize"]["request"], KEY),
            ("confirmed", KEY, ORDER_ID, "auth-42", EXAMPLES["quote"]["response"]),
        ])

    def test_multiple_products_reversed_stock_and_shipping(self):
        items = [{"product_id": "a", "quantity": 2}, {"product_id": "b", "quantity": 1}]
        self.replies["order_availability"] = (200, [
            {"product_id": "b", "available_units": 1}, {"product_id": "a", "available_units": 2}])
        self.replies["quote"] = (200, {"currency": "USD", "subtotal_cents": 4000,
                                       "shipping_cents": 599, "total_cents": 4599})
        self.replies["authorize"] = (201, {**EXAMPLES["authorize"]["response"], "amount_cents": 4599})
        status, response = self.submit({"city_id": "seattle", "items": items})
        self.assertEqual((status, response["total_cents"]), (201, 4599))
        self.assertEqual(self.calls[3][1]["amount_cents"], 4599)

    def test_forged_and_invalid_input_cannot_claim_a_key(self):
        line = BODY["items"][0]
        for body in (None, {}, {**BODY, "price_cents": 1}, {**BODY, "city_id": "a b"},
                     {**BODY, "items": [{**line, "price_cents": 1}]}, {**BODY, "items": []},
                     {**BODY, "items": [line, line]}, {**BODY, "items": [{**line, "quantity": True}]}):
            self.assertEqual(self.submit(body)[0], 400)
        self.assertEqual(self.submit(key=None)[0], 400)
        self.assertEqual(self.submit(path="/api/orders?price=1")[0], 400)
        self.journal.claim.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_replay_conflict_or_pending_never_calls_dependencies(self):
        stored = (201, CHECKOUT["response"])
        self.journal.claim.return_value = None, stored
        self.assertEqual(self.submit(), stored)
        for code in ("idempotency_conflict", "in_progress"):
            self.journal.claim.side_effect = ApiError(409, code, "Conflict.")
            self.assertEqual(self.submit()[1]["error"]["code"], code)
        self.assertEqual(self.calls, [])

    def test_shortage_and_malformed_availability_stop_before_quote(self):
        row = EXAMPLES["order_availability"]["response"][0]
        for stock, status in (([{**row, "available_units": 0}], 409), ([], 503), ([row, row], 503),
                              ([{**row, "available_units": True}], 503), (None, 503)):
            self.calls.clear()
            self.replies["order_availability"] = (200, stock)
            self.assertEqual(self.submit()[0], status)
            self.assertEqual([c[0] for c in self.calls], ["order_availability"])
        self.assertEqual(self.journal.fail.call_count, 5)

    def test_failed_inventory_or_quote_does_not_authorize(self):
        for name in ("quote", "order_availability"):
            for status in (503, 504):
                self.replies[name] = (status, {})
                actual, data = self.submit()
                self.assertEqual(actual, status)
                self.assertEqual(data["error"]["order_status"], "failed")
                self.assertEqual(self.journal.fail.call_args.args[1].body, data)
        self.assertEqual(self.journal.fail.call_count, 4)
        self.journal.pending.assert_not_called()
        self.assertFalse(any(c[0] == "authorize" for c in self.calls))

    def test_failure_to_persist_a_rejection_is_uncertain(self):
        self.replies["quote"] = (503, {})
        self.journal.fail.side_effect = order.unavailable("Order database")
        status, data = self.submit()
        self.assertEqual(status, 503)
        self.assertNotIn("order_status", data["error"])

    def test_invalid_quote_never_reaches_payment(self):
        for change in ({"currency": "EUR"}, {"shipping_cents": -1}, {"total_cents": 1},
                       {"subtotal_cents": True}, {"extra": 0}, {"total_cents": 69999.0}):
            self.replies["quote"] = (200, {**EXAMPLES["quote"]["response"], **change})
            self.assertEqual(self.submit()[0], 503)
        self.journal.pending.assert_not_called()
        self.assertFalse(any(c[0] == "authorize" for c in self.calls))

    def test_pending_commit_failure_prevents_payment(self):
        self.journal.pending.side_effect = order.unavailable("Order database")
        self.assertEqual(self.submit()[0], 503)
        self.assertEqual([c[0] for c in self.calls], ["order_availability", "quote"])

    def test_mismatched_authorization_stays_unresolved(self):
        for change in ({"status": "declined"}, {"amount_cents": 69999.0}, {"amount_cents": 10},
                       {"currency": "EUR"}, {"order_id": "other"}, {"authorization_id": ""}):
            self.replies["authorize"] = (201, {**EXAMPLES["authorize"]["response"], **change})
            self.assertEqual(self.submit()[0], 503)
        self.journal.confirm.assert_not_called()
        self.journal.fail.assert_not_called()

    def test_payment_timeout_no_automatic_retry(self):
        self.replies["authorize"] = (504, {"error": {"code": "dependency_timeout"}})
        status, data = self.submit()
        self.assertEqual(status, 504)
        self.assertNotIn("order_status", data["error"])
        self.assertEqual([c[0] for c in self.calls].count("authorize"), 1)
        self.journal.fail.assert_not_called()
        self.journal.confirm.assert_not_called()

    def test_confirmation_commit_failure_cannot_return_201(self):
        self.journal.confirm.side_effect = order.unavailable("Order database")
        status, data = self.submit()
        self.assertEqual(status, 503)
        self.assertNotIn("order_status", data["error"])
        self.journal.fail.assert_not_called()
        self.assertEqual([c[0] for c in self.calls].count("authorize"), 1)


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()
        self.journal = order.OrderJournal(self.db)
        self.execute = self.db.return_value.__enter__.return_value.execute

    def test_key_and_fingerprint_checked_before_replay(self):
        self.execute.return_value = result([{"order_id": ORDER_ID}])
        self.assertEqual(self.journal.claim(KEY, BODY), (ORDER_ID, None))
        _, values = self.execute.call_args.args
        self.assertEqual(values[0], KEY)
        self.assertEqual(json.loads(values[3]), BODY)
        row = {"request": BODY, "fingerprint": values[2], "http_status": 201, "response": CHECKOUT["response"]}
        self.execute.side_effect = [result([]), result([row]), result([]), result([row])]
        replay = self.journal.claim(KEY, dict(reversed(list(BODY.items()))))
        self.assertEqual(replay, (None, (201, CHECKOUT["response"])))
        with self.assertRaises(ApiError) as conflict:
            self.journal.claim(KEY, {**BODY, "city_id": "denver"})
        self.assertEqual(conflict.exception.body["error"]["code"], "idempotency_conflict")

    def test_state_transition_requires_exactly_one_row(self):
        self.execute.return_value.rowcount = 0
        with self.assertRaises(ApiError) as exc:
            self.journal.confirm(KEY, ORDER_ID, "auth-42", EXAMPLES["quote"]["response"])
        self.assertEqual(exc.exception.status, 409)


if __name__ == "__main__":
    unittest.main()
