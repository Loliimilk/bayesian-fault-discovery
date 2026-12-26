"""Check owner-local recovery, late decisions and the cross-journal gate."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "apps/store"), str(ROOT / "tools")]
from http_helpers import listening, result
from http_service import ApiError, KeyedRoute
from journal_audit import order_summary, payment_summary
import order
import payment
import reconcile_orders
import recovery


ROUTES = json.loads((ROOT / "contracts/http.json").read_text(encoding="utf-8"))["routes"]
KEY = ROUTES["checkout"]["headers"]["Idempotency-Key"]
QUOTE = ROUTES["quote"]["response"]
DECISION = ROUTES["lookup"]["response"]
PENDING = {"idempotency_key": KEY, "order_id": "order-42", "status": "pending", "quote": QUOTE}
CONFIRMED = {**PENDING, "status": "confirmed", "authorization_id": "auth-42",
             "http_status": 201, "response": ROUTES["checkout"]["response"]}
PAYMENT = {**DECISION, "idempotency_key": KEY, "fingerprint": payment.fingerprint(ROUTES["authorize"]["request"])}


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.journal = Mock()

    def test_only_get_with_original_key_and_no_body(self):
        calls = []

        @KeyedRoute
        def lookup(query, body, key):
            calls.append((query, body, key))
            return 200, DECISION

        with listening({("GET", payment.PATH): lookup}) as address:
            self.assertEqual(recovery.recover_one(self.journal, address, PENDING), "recovered")
        self.assertEqual(calls, [({}, None, KEY)])
        self.journal.confirm.assert_called_once_with(KEY, "order-42", "auth-42", QUOTE)

    def test_late_commit_requires_fresh_observation(self):
        with patch.object(recovery, "exchange", side_effect=[(404, {}), (200, DECISION)]) as fetch:
            self.assertEqual(recovery.recover_one(self.journal, None, PENDING), "not_visible")
            self.journal.confirm.assert_not_called()
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(recovery.recover_one(self.journal, None, PENDING), "recovered")
        self.journal.confirm.assert_called_once()

    def test_mismatch_and_malformed_decisions_never_confirm(self):
        for change in ({"order_id": "other"}, {"currency": "EUR"}, {"amount_cents": 70000},
                       {"amount_cents": 69999.0}, {"status": "declined"}, {"authorization_id": ""},
                       {"unexpected": True}):
            with patch.object(recovery, "exchange", return_value=(200, {**DECISION, **change})):
                self.assertEqual(recovery.recover_one(self.journal, None, PENDING), "mismatch")
        self.journal.confirm.assert_not_called()

    def test_dependency_errors_do_not_infer_decline_or_retry(self):
        for reply in ((201, DECISION), (503, {}), ApiError(504, "dependency_timeout", "Timeout.")):
            with patch.object(recovery, "exchange", side_effect=[reply]) as fetch:
                self.assertEqual(recovery.recover_one(self.journal, None, PENDING), "lookup_failed")
                fetch.assert_called_once_with("Payment", None, payment.PATH, key=KEY)
        self.assertFalse(self.journal.mock_calls)

    def test_bad_local_quote_or_key_never_leaves_order(self):
        for change in ({"quote": {**QUOTE, "total_cents": 1}}, {"idempotency_key": "bad key"}):
            with patch.object(recovery, "exchange") as fetch, self.assertRaises(ApiError):
                recovery.recover_one(self.journal, None, {**PENDING, **change})
            fetch.assert_not_called()

    def test_concurrent_state_change_blocks_repair(self):
        connection = MagicMock()
        execute = connection.return_value.__enter__.return_value.execute
        execute.return_value.rowcount = 0
        with patch.object(recovery, "exchange", return_value=(200, DECISION)):
            outcome = recovery.recover_one(order.OrderJournal(connection), None, PENDING)
        self.assertEqual(outcome, "write_failed")
        sql, params = execute.call_args.args
        self.assertIn("status = 'pending'", sql)
        self.assertIn("quote = %s::jsonb", sql)
        self.assertEqual(params[2:4], (KEY, "order-42"))
        self.assertEqual(json.loads(params[4]), QUOTE)

    def test_targeted_missing_terminal_or_checking_key_is_read_only(self):
        db = MagicMock()
        execute = db.return_value.__enter__.return_value.execute
        for state in ("checking", "confirmed", "failed", "unknown_key"):
            execute.return_value = result([] if state == "unknown_key" else [{"status": state}])
            with patch.object(recovery, "exchange") as fetch:
                self.assertEqual(recovery.recover(db, None, KEY), {state: 1})
                fetch.assert_not_called()
                self.assertEqual(execute.call_args.args[1], (KEY,))


class GateTests(unittest.TestCase):
    def setUp(self):
        self.orders = order_summary([CONFIRMED])
        self.payments = payment_summary([PAYMENT])

    def runner(self, *outputs):
        return Mock(side_effect=[json.dumps(value).encode() for value in outputs])

    def test_matching_snapshots_hide_keys_and_use_only_owner_commands(self):
        run = self.runner(self.orders, self.payments, self.orders, self.payments)
        report = reconcile_orders.reconcile(run)
        self.assertTrue(report["settled"])
        for secret in (KEY, "auth-42", "order-42"):
            self.assertNotIn(secret, json.dumps(report))
        self.assertEqual([call.args[2] for call in run.call_args_list], ["order", "payment"] * 2)
        self.assertTrue(all(call.args[-1] == "journal_audit.py" for call in run.call_args_list))

    def test_equal_counts_cannot_hide_mismatched_join_fields(self):
        for change in ({"idempotency_key": "other"}, {"authorization_id": "auth-2"},
                       {"amount_cents": 80000}, {"order_id": "other"}):
            row = {**PAYMENT, **change}
            row["fingerprint"] = payment.fingerprint({k: row[k] for k in ("order_id", "amount_cents", "currency")})
            report = reconcile_orders.reconcile(self.runner(self.orders, payment_summary([row])))
            self.assertEqual(report["reasons"], ["journal_mismatch"])
            self.assertFalse(report["settled"])

    def test_missing_and_orphan_payment_block(self):
        for left, right in ((order_summary([]), self.payments), (self.orders, payment_summary([]))):
            self.assertFalse(reconcile_orders.reconcile(self.runner(left, right))["settled"])

    def test_targeted_repair_cannot_hide_other_pending_or_checking_rows(self):
        for state in ("pending", "checking"):
            orders = order_summary([CONFIRMED, {"status": state}])
            run = self.runner({"recovered": 1}, orders, self.payments)
            report = reconcile_orders.reconcile(run, True, KEY)
            self.assertEqual(report["reasons"], ["unresolved_orders"])
            self.assertEqual(json.loads(run.call_args_list[0].kwargs["stdin"]), KEY)

    def test_changing_snapshots_block(self):
        run = self.runner(self.orders, self.payments, self.orders, payment_summary([]))
        self.assertEqual(reconcile_orders.reconcile(run)["reasons"], ["journals_changed"])

    def test_incomplete_recovery_blocks_even_when_counts_match(self):
        for outcome in ("unknown_key", "lookup_failed", "mismatch", "not_visible", "write_failed"):
            run = self.runner({outcome: 1}, self.orders, self.payments)
            self.assertFalse(reconcile_orders.reconcile(run, True)["settled"])

    def test_inconsistent_owner_records_rejected(self):
        with self.assertRaises(ValueError):
            payment_summary([{**PAYMENT, "fingerprint": "wrong"}])
        with self.assertRaises(ValueError):
            order_summary([{**CONFIRMED, "response": {}}])

    def test_cli_exit_codes_fail_closed(self):
        for expected, answers in ((0, [self.orders, self.payments] * 2), (2, [self.orders, payment_summary([])]),
                                  (1, [{}]), (1, [self.payments]), (1, [{"owner": "order", "counts": []}])):
            output = io.StringIO()
            with patch.object(sys, "argv", ["reconcile_orders.py"]), redirect_stdout(output), \
                    patch.object(reconcile_orders, "compose", self.runner(*answers)):
                self.assertEqual(reconcile_orders.main(), expected)
            self.assertEqual(json.loads(output.getvalue())["settled"], expected == 0)


if __name__ == "__main__":
    unittest.main()
