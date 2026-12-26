"""Run inside Order after traffic drains. Never submit an authorization."""
from collections import Counter
import json
import os
import sys

from downstream import exchange
from http_service import ApiError, identifier, request_key
from order import OrderJournal, order_db, validate_quote, verified_authorization


def recover_one(journal, payment, row):
    key = request_key(row["idempotency_key"])
    order_id = identifier(row["order_id"])
    quote = validate_quote(row["quote"])
    try:
        status, data = exchange("Payment", payment, "/internal/authorizations", key=key)
    except ApiError:
        return "lookup_failed"
    if status == 404:
        return "not_visible"
    if status != 200:
        return "lookup_failed"
    try:
        authorization_id = verified_authorization(data, order_id, quote)
    except ApiError:
        return "mismatch"
    try:
        journal.confirm(key, order_id, authorization_id, quote)
    except ApiError:
        return "write_failed"
    return "recovered"


def recover(open_db, payment, key=None):
    # Read a snapshot, then release the connection before making HTTP calls.
    with open_db() as db:
        if key is None:
            rows = db.execute("""
                SELECT idempotency_key, order_id, status, quote FROM orders
                WHERE status = 'pending' ORDER BY idempotency_key
            """).fetchall()
        else:
            rows = db.execute("""
                SELECT idempotency_key, order_id, status, quote FROM orders
                WHERE idempotency_key = %s
            """, (request_key(key),)).fetchall()
            if not rows:
                return {"unknown_key": 1}

    journal = OrderJournal(open_db)
    outcomes = Counter()
    for row in rows:
        if row["status"] == "pending":
            outcomes[recover_one(journal, payment, row)] += 1
        else:
            outcomes[row["status"]] += 1
    return dict(outcomes)


if __name__ == "__main__":
    # The caller sends a JSON string for one key, or null for all pending rows.
    scope = json.load(sys.stdin)
    print(json.dumps(recover(order_db, (os.environ["PAYMENT_HOST"], 8080), scope)))
