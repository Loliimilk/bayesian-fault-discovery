"""Summarize one owner's journal without exporting keys or order details."""
from hashlib import sha256
import json
import os

from http_service import identifier, request_key


def summary(owner, counts, entries):
    encoded = json.dumps(sorted(entries), separators=(",", ":")).encode()
    return {"owner": owner, "counts": counts, "digest": sha256(encoded).hexdigest()}


def order_summary(rows):
    from order import confirmation, validate_quote

    counts = dict.fromkeys(("checking", "pending", "failed", "confirmed"), 0)
    entries = []
    for row in rows:
        counts[row["status"]] += 1
        if row["status"] != "confirmed":
            continue
        key = request_key(row["idempotency_key"])
        order_id = identifier(row["order_id"])
        quote = validate_quote(row["quote"])
        if row["http_status"] != 201 or row["response"] != confirmation(order_id, quote):
            raise ValueError("Invalid confirmed order")
        entries.append((key, order_id, quote["currency"], quote["total_cents"],
                        identifier(row["authorization_id"])))
    return summary("order", counts, entries)


def payment_summary(rows):
    from payment import fingerprint

    entries = []
    for row in rows:
        body = {k: row[k] for k in ("order_id", "amount_cents", "currency")}
        if row["status"] != "authorized" or fingerprint(body) != row["fingerprint"]:
            raise ValueError("Invalid payment decision")
        entries.append((request_key(row["idempotency_key"]), row["order_id"], row["currency"],
                        row["amount_cents"], identifier(row["authorization_id"])))
    return summary("payment", {"authorized": len(entries)}, entries)


def audit(owner):
    if owner == "order":
        from order import order_db
        with order_db() as db:
            rows = db.execute("""
                SELECT idempotency_key, order_id, status, quote, authorization_id, http_status, response
                FROM orders
            """).fetchall()
        return order_summary(rows)
    if owner == "payment":
        from payment import payment_db
        with payment_db() as db:
            rows = db.execute("SELECT * FROM authorizations").fetchall()
        return payment_summary(rows)
    raise ValueError("Unexpected journal owner")


if __name__ == "__main__":
    print(json.dumps(audit(os.environ["PGDATABASE"])))
