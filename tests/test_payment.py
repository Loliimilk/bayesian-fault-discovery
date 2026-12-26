"""Check the internal authorization contract over loopback HTTP."""
from contextlib import ExitStack
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps/store"))
from http_helpers import listening, result
from http_service import ApiError
import payment


EXAMPLE = json.loads((ROOT / "contracts/http.json").read_text(encoding="utf-8"))["routes"]["authorize"]
BODY = EXAMPLE["request"]
RESPONSE = EXAMPLE["response"]
KEY = EXAMPLE["headers"]["Idempotency-Key"]
PATH = EXAMPLE["path"]


class PaymentTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.open_db = MagicMock()
        self.connection = self.open_db.return_value
        self.execute = self.connection.__enter__.return_value.execute
        self.address = stack.enter_context(listening(payment.routes(self.open_db)))

    def request(self, body=None, keys=(KEY,), path=PATH):
        client = HTTPConnection(*self.address, timeout=4)
        try:
            client.putrequest("GET" if body is None else "POST", path)
            for key in keys:
                client.putheader("Idempotency-Key", key)
            data = None
            if body is not None:
                data = json.dumps(body).encode() if not isinstance(body, bytes) else body
                client.putheader("Content-Type", "application/json")
                client.putheader("Content-Length", str(len(data)))
            client.endheaders(data)
            with client.getresponse() as response:
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
                return response.status, json.load(response)
        finally:
            client.close()

    def previous(self, acquired=True):
        row = {**RESPONSE, "fingerprint": payment.fingerprint(BODY)}
        self.execute.side_effect = [result([{"acquired": acquired}]), result([row])]

    def test_create_returns_only_committed_decision(self):
        self.execute.side_effect = [result([{"acquired": True}]), result([]), result([RESPONSE])]
        self.assertEqual(self.request(BODY), (201, RESPONSE))
        self.connection.__exit__.assert_called_once_with(None, None, None)
        statement, values = self.execute.call_args.args
        self.assertIn("INSERT INTO authorizations", statement)
        self.assertEqual(values[:5], (KEY, payment.fingerprint(BODY), "order-42", 69999, "USD"))
        self.assertRegex(values[5], r"^auth-[0-9a-f]{32}$")

    def test_commit_failure_cannot_return_success(self):
        self.execute.side_effect = [result([{"acquired": True}]), result([]), result([RESPONSE])]
        self.connection.__exit__.side_effect = ApiError(503, "dependency_unavailable", "Unavailable.")
        self.assertEqual(self.request(BODY)[0], 503)

    def test_replay_preserves_id_and_ignores_json_order(self):
        for acquired in (True, False):
            self.previous(acquired)
            self.assertEqual(self.request(dict(reversed(list(BODY.items())))), (201, RESPONSE))
        self.assertEqual(self.execute.call_count, 4)

    def test_changed_amount_or_order_conflicts(self):
        for change in ({"amount_cents": 70000}, {"order_id": "order-1"}):
            self.previous()
            status, body = self.request({**BODY, **change})
            self.assertEqual((status, body["error"]["code"]), (409, "idempotency_conflict"))
        self.assertEqual(self.execute.call_count, 4)

    def test_uncommitted_duplicate_never_writes(self):
        self.execute.side_effect = [result([{"acquired": False}]), result([])]
        status, body = self.request(BODY)
        self.assertEqual((status, body["error"]["code"]), (409, "in_progress"))
        self.assertEqual(self.execute.call_count, 2)

    def test_read_only_lookup_never_exposes_fingerprint(self):
        self.execute.side_effect = [result([]), result([{**RESPONSE, "fingerprint": "private"}])]
        status, body = self.request()
        self.assertEqual((status, body["error"]["code"]), (404, "authorization_not_found"))
        self.assertEqual(self.request(), (200, RESPONSE))
        for call in self.execute.call_args_list:
            self.assertTrue(call.args[0].strip().startswith("SELECT"))
            self.assertEqual(call.args[1], (KEY,))

    def test_missing_ambiguous_or_malformed_key_rejected_before_sql(self):
        for keys in ((), ("",), (KEY, KEY), ("a,b",), ("has space",), ("x" * 129,)):
            for body in (None, BODY):
                self.assertEqual(self.request(body, keys=keys)[0], 400)
        for body in (None, BODY):
            self.assertEqual(self.request(body, path=PATH + "?key=x")[0], 400)
        self.open_db.assert_not_called()

    def test_opaque_key_is_case_sensitive(self):
        self.execute.return_value = result([])
        for key in ("Batch-01", "batch-01", "A" * 128):
            self.assertEqual(self.request(keys=(key,))[0], 404)
            self.assertEqual(self.execute.call_args.args[1], (key,))

    def test_only_integer_usd_amounts_and_expected_fields(self):
        for value in (0, -1, True, 3.5, "69999", None, 2**63):
            self.assertEqual(self.request({**BODY, "amount_cents": value})[0], 400)
        for change in ({"currency": "EUR"}, {"order_id": ""}, {"order_id": 42},
                       {"extra": "unexpected"}, {"status": "authorized"}):
            self.assertEqual(self.request({**BODY, **change})[0], 400)
        for body in ({}, [], b'{"currency":"USD","currency":"USD","order_id":"o","amount_cents":1}'):
            self.assertEqual(self.request(body)[0], 400)
        self.open_db.assert_not_called()

    def test_internal_route_only(self):
        self.assertEqual(self.request(path="/api/orders")[0], 404)
        self.assertEqual(self.request(path="/readyz")[0], 404)
        self.open_db.assert_not_called()


if __name__ == "__main__":
    unittest.main()
