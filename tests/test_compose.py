"""Offline checks for the single-use Compose acceptance criteria."""
from copy import deepcopy
import json
from pathlib import Path
import runpy
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import check_compose as check
from local_env import DATABASES
from trial_store import baseline
from payment import fingerprint


class ComposeTests(unittest.TestCase):
    def test_listing_uses_only_seattle_stock_and_includes_all_products(self):
        expected, _ = baseline()
        rows = check.listing(expected, "seattle")
        self.assertEqual(len(rows), 80)
        self.assertEqual(rows[0]["id"], "summit-x")
        self.assertEqual(rows[0]["price_cents"], 69999)
        self.assertEqual(rows[0]["available_units"], 3)
        stores = {s["id"] for s in expected["inventory"]["stores"] if s["city_id"] == "seattle"}
        for row in expected["inventory"]["stock"]:
            if row["store_id"] not in stores:
                row["quantity"] += 1
        self.assertEqual(check.listing(expected, "seattle"), rows)

    def test_authentication_failure_only(self):
        class ConnectionErrorStub(Exception):
            sqlstate = None

        connect = MagicMock()
        modules = {"psycopg": SimpleNamespace(OperationalError=ConnectionErrorStub),
                   "database": SimpleNamespace(connect=connect)}
        with patch.dict(sys.modules, modules):
            probe = runpy.run_path(str(ROOT / "apps/store/db_probe.py"))["probe"]
        targets = {"catalog": "catalog-db", "order": "order-db"}
        env = SimpleNamespace(environ={"PGHOST": "order-db", "PGDATABASE": "order"})
        with patch.dict(probe.__globals__, os=env), \
                patch.object(Path, "iterdir", return_value=[Path("order_app")]):
            for error in ("timeout", "could not resolve host", 'password authentication failed for user "other"'):
                connect.side_effect = ConnectionErrorStub(error)
                with self.assertRaisesRegex(SystemExit, "Connection error"):
                    probe(targets, "order")
            connect.side_effect = None
            with self.assertRaisesRegex(SystemExit, "cross-service access"):
                probe(targets, "order")

    def test_complete_access_matrix_required(self):
        identities = {owner: {"1": owner} for owner in DATABASES}
        matrix = {name: {"instances": {name: name}, "denied": 4,
                         "rejected_databases": sorted(set(DATABASES) - {name})} for name in DATABASES}
        check.check_matrix(matrix, identities)
        for field, value in (("instances", {"order": "payment"}), ("denied", 3),
                             ("rejected_databases", ["pricing"] * 4)):
            wrong = deepcopy(matrix)
            wrong["order"][field] = value
            with self.assertRaises(RuntimeError):
                check.check_matrix(wrong, identities)
        del matrix["order"]
        with self.assertRaises(RuntimeError):
            check.check_matrix(matrix, identities)

    def test_unknown_payment_must_not_look_like_a_pre_authorization_failure(self):
        error = {"error": {"code": "dependency_unavailable", "message": "Payment is unavailable."}}
        check.unavailable(error, "payment", checkout=True)
        error["error"]["order_status"] = "failed"
        with self.assertRaises(RuntimeError):
            check.unavailable(error, "payment", checkout=True)
        error["error"]["message"] = "Pricing is unavailable."
        check.unavailable(error, "pricing", checkout=True)
        with self.assertRaises(RuntimeError):
            check.unavailable(error, "pricing", checkout=False)

    def test_journal_must_match_each_http_key_even_if_counts_match(self):
        routes = json.loads((ROOT / "contracts/http.json").read_bytes())["routes"]
        body = routes["checkout"]["request"]
        receipts, orders, payments = {}, [], []
        for i in range(3):
            key, order, auth = f"key-{i}", f"order-{i}", f"auth-{i}"
            receipts[key] = {**routes["checkout"]["response"], "order_id": order}
            orders.append({"status": "confirmed", "idempotency_key": key, "order_id": order,
                           "authorization_id": auth, "request": body, "response": receipts[key],
                           "http_status": 201, "quote": routes["quote"]["response"]})
            request = {**routes["authorize"]["request"], "order_id": order}
            payments.append({**request, "status": "authorized", "authorization_id": auth,
                             "idempotency_key": key, "fingerprint": fingerprint(request)})
        blocked = {"pricing": "price-key", "payment": "payment-key"}
        failure = {"error": {"code": "dependency_unavailable", "message": "Pricing is unavailable.",
                             "order_status": "failed"}}
        orders.extend([{"idempotency_key": "price-key", "status": "failed", "request": body,
                        "http_status": 503, "response": failure},
                       {"idempotency_key": "payment-key", "status": "pending", "request": body}])
        state = {"order": {"orders": orders}, "payment": {"authorizations": payments}}
        check.check_journals(state, receipts, blocked, body)
        wrong = {"payment": "price-key", "pricing": "payment-key"}
        with self.assertRaises(RuntimeError):
            check.check_journals(state, receipts, wrong, body)
        payments[0]["authorization_id"] = "auth-other"
        with self.assertRaises(RuntimeError):
            check.check_journals(state, receipts, blocked, body)

    def test_outage_restart_even_on_assertion_failure(self):
        stack = Mock()
        running = " ".join(check.TARGETS - {"payment"}).encode()
        stack.run.side_effect = [b"", running, b""]
        with self.assertRaisesRegex(RuntimeError, "test failed"):
            with check.outage(stack, "payment"):
                raise RuntimeError("test failed")
        stack.run.assert_called_with("start", "--wait", "--wait-timeout", "90", "payment")
        self.assertEqual(stack.check.call_count, 2)

    def test_wrong_outage_scope_prevents_requests(self):
        stack = Mock()
        stack.run.return_value = b"gateway catalog"
        with self.assertRaisesRegex(RuntimeError, "scope"):
            with check.outage(stack, "pricing"):
                self.fail("Only a single dependency can be stopped")

    def test_unexpected_status_saved_before_rejection(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(check, "HTTPConnection") as connection:
            stack = Mock(directory=Path(tmp))
            stack.expected, stack.manifest = baseline()
            stack.run.return_value = b"127.0.0.1:38001"
            response = connection.return_value.getresponse.return_value.__enter__.return_value
            response.status = 502
            response.getheaders.return_value = []
            response.read.return_value = b"unexpected"
            with patch("builtins.print"), self.assertRaisesRegex(RuntimeError, "expected HTTP"):
                check.Client(stack).request("browse", 200)
            event = json.loads((Path(tmp) / "01-browse.json").read_bytes())
            self.assertEqual((event["status"], event["body"]), (502, "unexpected"))
            connection.return_value.request.assert_called_once()


if __name__ == "__main__":
    unittest.main()
