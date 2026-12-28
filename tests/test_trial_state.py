"""Offline maintenance gates. No Docker or external database required."""
from contextlib import nullcontext
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
from threading import Event, Thread
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import trial_state
import trial_sql
from trial_store import baseline, plan, save, verify
from http_service import DrainingServer
from payment import fingerprint


ROUTES = json.loads((ROOT / "contracts/http.json").read_bytes())["routes"]
KEY = ROUTES["checkout"]["headers"]["Idempotency-Key"]
BODY = ROUTES["checkout"]["request"]


def matched(state):
    canonical = json.dumps(BODY, sort_keys=True, separators=(",", ":")).encode()
    state["order"]["orders"].append({
        "idempotency_key": KEY, "order_id": "order-42", "status": "confirmed",
        "request": BODY, "fingerprint": sha256(canonical).hexdigest(),
        "quote": ROUTES["quote"]["response"], "authorization_id": "auth-42",
        "http_status": 201, "response": ROUTES["checkout"]["response"],
    })
    state["payment"]["authorizations"].append({
        **ROUTES["lookup"]["response"], "idempotency_key": KEY,
        "fingerprint": fingerprint(ROUTES["authorize"]["request"]),
    })


class TrialTests(unittest.TestCase):
    def setUp(self):
        self.expected, self.manifest = baseline()
        self.state = deepcopy(self.expected)

    def changes(self, mode="restore"):
        return plan(self.state, self.expected, mode, {KEY}, BODY)[1]

    def test_server_waits_for_an_accepted_request(self):
        entered, release, closed = Event(), Event(), Event()

        def request(*args):
            entered.set()
            release.wait(5)

        server = DrainingServer(("127.0.0.1", 0), request)
        server.shutdown_request = Mock()
        server.process_request(object(), ("127.0.0.1", 1))

        def close():
            server.server_close()
            closed.set()

        thread = Thread(target=close)
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertEqual(server.activity(None, None), (200, {"accepted": 1, "in_flight": 1}))
            self.assertFalse(closed.wait(0.1))
        finally:
            release.set()
            thread.join(3)
        self.assertTrue(closed.is_set())
        self.assertEqual(server.activity(None, None), (200, {"accepted": 1, "in_flight": 0}))
        server.shutdown_request.assert_called_once()

    def test_hashes_include_all_stock_and_derived_ids(self):
        self.state["inventory"]["stock"].reverse()
        self.assertEqual(len(verify(self.state, self.expected, self.manifest)), 5)
        for table in ("stock", "product_ids"):
            with self.subTest(table=table), self.assertRaises(RuntimeError):
                copy = deepcopy(self.state)
                copy["inventory"][table].pop()
                verify(copy, self.expected, self.manifest)

    def test_refill_does_not_clear_journals(self):
        matched(self.state)
        self.assertFalse(self.changes("refill"))
        missing = self.state["inventory"]["stock"].pop()
        self.assertEqual(self.changes("refill"), {"stock": [missing]})
        self.state["inventory"]["stock"].append(missing)
        self.assertFalse(self.changes("refill"))
        self.assertEqual(set(self.changes()), {"orders", "authorizations"})

    def test_refill_rejects_modified_stock(self):
        self.state["inventory"]["stock"][0]["quantity"] += 1
        with self.assertRaises(RuntimeError):
            self.changes("refill")
        self.assertEqual(self.changes(), {"stock": self.expected["inventory"]["stock"][:1]})

    def test_foreign_catalog_price_and_unknown_owner_block_all_changes(self):
        for kind in ("foreign", "price", "owner", "duplicate"):
            self.state = deepcopy(self.expected)
            matched(self.state)
            if kind == "owner":
                self.state["extra"] = {}
            elif kind == "price":
                self.state["pricing"]["prices"][0]["price_cents"] += 1
            elif kind == "duplicate":
                self.state["catalog"]["products"].append(self.state["catalog"]["products"][0])
            else:
                self.state["catalog"]["products"].append({"id": "foreign"})
            with self.subTest(kind=kind), self.assertRaises(RuntimeError):
                self.changes()

    def test_no_prefix_or_unissued_key_can_authorize_cleanup(self):
        matched(self.state)
        for keys in (set(), {KEY[:-1]}, {KEY + "-other"}):
            with self.assertRaises(RuntimeError):
                plan(self.state, self.expected, "restore", keys, BODY)

    def test_pending_checking_and_mismatched_pairs_fail_closed(self):
        matched(self.state)
        order = self.state["order"]["orders"][0]
        for status in ("checking", "pending"):
            order["status"] = status
            with self.assertRaises(RuntimeError):
                self.changes()
        order["status"] = "confirmed"
        self.state["payment"]["authorizations"][0]["authorization_id"] = "auth-99"
        with self.assertRaises(RuntimeError):
            self.changes()
        self.state["payment"]["authorizations"].clear()
        with self.assertRaises(RuntimeError):
            self.changes()

    def test_recorded_failure_needs_no_authorization(self):
        matched(self.state)
        self.state["payment"]["authorizations"].clear()
        row = self.state["order"]["orders"][0]
        row.update(status="failed", http_status=503, authorization_id=None, quote=None,
                   response={"error": {"code": "dependency_unavailable", "order_status": "failed"}})
        self.assertEqual(self.changes(), {"orders": [row]})

    def test_wrong_payload_or_fingerprint(self):
        matched(self.state)
        row = self.state["order"]["orders"][0]
        row["request"] = {**BODY, "city_id": "denver"}
        with self.assertRaises(RuntimeError):
            self.changes()
        row["request"] = BODY
        row["fingerprint"] = "0" * 64
        with self.assertRaises(RuntimeError):
            self.changes()

    def test_refill_never_deletes_and_restore_is_key_scoped(self):
        with self.assertRaises(RuntimeError):
            trial_sql.statement("orders", [{"idempotency_key": KEY}], "refill")
        sql = trial_sql.statement("orders", [{"idempotency_key": KEY}], "restore")
        self.assertIn("WHERE idempotency_key IN", sql)
        self.assertNotIn(KEY, sql)
        with self.assertRaises(RuntimeError):
            trial_sql.statement("unknown", [1], "restore")

    def test_no_overwrite(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "before.json"
            digest = save(path, {"original": 1})
            with self.assertRaises(FileExistsError):
                save(path, {})
            self.assertEqual(sha256(path.read_bytes()).hexdigest(), digest)


    def test_export_failure_or_foreign_data_prevents_writes_and_reuse(self):
        for failure in ("export", "unowned"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as folder:
                trial = object.__new__(trial_state.Trial)
                trial.phase, trial.project = "stopped", "test"
                trial.expected, trial.manifest = self.expected, self.manifest
                trial.instances, trial.directory = {}, Path(folder)
                trial.check = Mock()
                trial.locked = Mock(return_value=nullcontext({}))
                trial.keys = set() if failure == "unowned" else {KEY}
                self.state = deepcopy(self.expected)
                matched(self.state)
                trial.read = Mock(return_value=self.state)
                with patch.object(trial_state, "save", side_effect=OSError) as export, \
                        patch.object(trial_sql, "apply") as apply:
                    with self.assertRaises(OSError if failure == "export" else RuntimeError):
                        trial.maintain("restore")
                    apply.assert_not_called()
                    self.assertEqual(export.call_count, int(failure == "export"))
                self.assertEqual(trial.phase, "blocked")
                with self.assertRaises(RuntimeError):
                    trial.start()

    def test_drain_stops_callers_first_and_rejects_unclean_exit(self):
        trial = object.__new__(trial_state.Trial)
        trial.phase, trial.run = "running", Mock()
        trial.check = Mock(side_effect=[None, RuntimeError("unclean exit")])
        with self.assertRaises(RuntimeError):
            trial.drain()
        self.assertEqual([call.args[3:] for call in trial.run.call_args_list],
                         [("gateway",), ("catalog", "order"), ("inventory", "pricing", "payment")])
        with self.assertRaises(RuntimeError):
            trial.maintain("restore")

    def test_replaced_instance_blocks_maintenance(self):
        trial = object.__new__(trial_state.Trial)
        trial.ids = dict.fromkeys(trial_state.DATABASES.values(), "a" * 64)
        trial.instances, trial.expected = {"old": "instance"}, self.expected
        with patch.object(trial_sql, "transaction",
                          side_effect=lambda c, owner, tables: nullcontext((Mock(), {"1": owner}))):
            with self.assertRaisesRegex(RuntimeError, "Database replaced"):
                with trial.locked():
                    self.fail("Unexpected write access")


if __name__ == "__main__":
    unittest.main()
