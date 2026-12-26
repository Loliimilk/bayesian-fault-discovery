"""Seed isolated late and unmatched decisions and verify a recovered replay."""
import os
import sys


def prepare():
    from downstream import exchange
    from order import OrderJournal, order_db

    body = {"city_id": "seattle", "items": [{"product_id": "summit-x", "quantity": 1}]}
    key = "lost-reply"
    with order_db() as db:
        row = db.execute("SELECT * FROM orders WHERE idempotency_key = %s", (key,)).fetchone()
    assert row["status"] == "confirmed"
    status, decision = exchange("Payment", ("payment", 8080), "/internal/authorizations", key=key)
    assert status == 200 and decision["authorization_id"] == row["authorization_id"]
    assert exchange("Order", ("order", 8080), "/api/orders", body, key) == (201, row["response"])

    journal = OrderJournal(order_db)
    order_id, replay = journal.claim("late-commit", body)
    assert replay is None
    journal.pending(order_id, row["quote"])
    print(order_id)


def seed(key, order_id):
    # Test fixture only. Create the first decision directly in its owner's transaction.
    from payment import authorize, fingerprint, payment_db

    body = {"currency": "USD", "amount_cents": 69999, "order_id": order_id}
    with payment_db() as db:
        assert not db.execute("SELECT 1 FROM authorizations WHERE idempotency_key = %s", (key,)).fetchone()
        authorize(db, key, body, fingerprint(body))


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run this probe with assertions enabled")
    if os.environ["PGDATABASE"] == "order" and sys.argv[1:] == ["prepare"]:
        prepare()
    elif os.environ["PGDATABASE"] == "payment" and sys.argv[1] in ("late-commit", "orphan"):
        seed(*sys.argv[1:])
    else:
        raise ValueError("Unexpected fixture owner or action")
