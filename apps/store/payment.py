"""Persist one simulated USD authorization per idempotency key."""
from hashlib import sha256
import json
from uuid import uuid4

from http_service import ApiError, KeyedRoute, identifier, invalid, serve
from service_db import application_db, database_ready


PATH = "/internal/authorizations"


def fingerprint(body):
    if not isinstance(body, dict) or set(body) != {"order_id", "amount_cents", "currency"}:
        raise invalid()
    identifier(body["order_id"])
    amount = body["amount_cents"]
    if body["currency"] != "USD" or type(amount) is not int or not 1 <= amount <= 2**63 - 1:
        raise invalid()
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode()).hexdigest()


def find(db, key):
    return db.execute("""
        SELECT order_id, amount_cents, currency, authorization_id, status, fingerprint
        FROM authorizations WHERE idempotency_key = %s
    """, (key,)).fetchone()


def decision(row):
    return {field: row[field] for field in ("order_id", "amount_cents", "currency", "authorization_id", "status")}


def authorize(db, key, body, digest):
    # A separate SELECT sees commits made before we acquired the lock at READ COMMITTED.
    acquired = db.execute("""
        SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0)) AS acquired
    """, (key,)).fetchone()["acquired"]
    previous = find(db, key)
    if previous:
        if previous["fingerprint"] != digest or any(previous[k] != v for k, v in body.items()):
            raise ApiError(409, "idempotency_conflict", "This key belongs to a different request.")
        return decision(previous)
    if not acquired:
        raise ApiError(409, "in_progress", "This request is still in progress.")
    return db.execute("""
        INSERT INTO authorizations
            (idempotency_key, fingerprint, order_id, amount_cents, currency, authorization_id, status)
        VALUES (%s, %s, %s, %s, %s, %s, 'authorized')
        RETURNING order_id, amount_cents, currency, authorization_id, status
    """, (key, digest, body["order_id"], body["amount_cents"], body["currency"],
          "auth-" + uuid4().hex)).fetchone()


def routes(open_db):
    @KeyedRoute
    def create(query, body, key):
        if query:
            raise invalid()
        digest = fingerprint(body)
        with open_db() as db:
            result = authorize(db, key, body, digest)
        return 201, result

    @KeyedRoute
    def lookup(query, body, key):
        if query:
            raise invalid()
        with open_db() as db:
            row = find(db, key)
        if row is None:
            raise ApiError(404, "authorization_not_found", "No authorization is visible for this key.")
        return 200, decision(row)

    return {("POST", PATH): create, ("GET", PATH): lookup}


def payment_db():
    return application_db("payment")


if __name__ == "__main__":
    serve("payment", routes(payment_db), lambda: database_ready(payment_db))
