"""Exercise the Payment API and its PostgreSQL guarantees in an isolated project."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.client import HTTPConnection
import json
import sys
from threading import Barrier

import psycopg

from payment import payment_db


KEY = "example-01-checkout-42"
BODY = {"order_id": "order-42", "currency": "USD", "amount_cents": 69999}
PATH = "/internal/authorizations"


def request(body=None, key=KEY, path=PATH, port=8080):
    client = HTTPConnection("payment", port, timeout=8)
    try:
        headers = {"Idempotency-Key": key, "Content-Type": "application/json"}
        data = json.dumps(body) if body is not None else None
        client.request("GET" if body is None else "POST", path, data, headers)
        with client.getresponse() as response:
            assert response.getheader("Cache-Control") == "no-store"
            raw = response.read()
            return response.status, raw if path == "/metrics" else json.loads(raw)
    finally:
        client.close()


def error(reply, status, code):
    assert reply[0] == status and reply[1]["error"]["code"] == code, reply


def journal():
    with payment_db() as db:
        return db.execute("SELECT * FROM authorizations").fetchall()


def check_concurrency(expected):
    rows = journal()
    assert rows == [] and hashlib.sha256(b"[]\n").hexdigest() == expected
    error(request(), 404, "authorization_not_found")
    with payment_db() as db:
        permissions = db.execute("""
            SELECT current_user AS role, current_database() AS database,
                   has_table_privilege('authorizations', 'UPDATE,DELETE,TRUNCATE') AS mutable
        """).fetchone()
        assert permissions == {"role": "payment_app", "database": "payment", "mutable": False}
        # Hold a real writer lock on a separate connection for a deterministic overlap.
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (KEY,))
        error(request(BODY), 409, "in_progress")
        error(request(), 404, "authorization_not_found")
    assert journal() == []
    gate = Barrier(2, timeout=8)

    def send():
        gate.wait()
        return request(BODY)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(send) for _ in range(2)]
        replies = [f.result() for f in futures]
    decisions = [body for status, body in replies if status == 201]
    assert decisions and all(row == decisions[0] for row in decisions)
    for reply in replies:
        if reply[0] != 201:
            error(reply, 409, "in_progress")
    assert request() == (200, decisions[0])
    assert len(journal()) == 1
    print("Held key: 409 in_progress. Concurrent POST statuses:", [r[0] for r in replies], "One decision.")

    try:
        with payment_db() as db:
            db.execute("""
                INSERT INTO authorizations
                    (idempotency_key, fingerprint, order_id, amount_cents, currency, authorization_id, status)
                SELECT idempotency_key, fingerprint, order_id, amount_cents, currency, 'auth-other', status
                FROM authorizations
            """)
    except psycopg.errors.UniqueViolation as exc:
        assert exc.diag.constraint_name == "authorizations_pkey"
    else:
        raise AssertionError("Database accepted a duplicate key")


def check_decision():
    row, = journal()
    assert row["idempotency_key"] == KEY
    canonical = json.dumps(BODY, sort_keys=True, separators=(",", ":")).encode()
    assert row["fingerprint"] == hashlib.sha256(canonical).hexdigest()
    result = {**BODY, "authorization_id": row["authorization_id"], "status": "authorized"}
    assert row == {**result, "idempotency_key": KEY, "fingerprint": row["fingerprint"]}
    assert request() == (200, result)
    assert request(dict(reversed(list(BODY.items())))) == (201, result)
    for change in ({"amount_cents": 70000}, {"order_id": "order-43"}):
        error(request({**BODY, **change}), 409, "idempotency_conflict")
    error(request(key="unseen"), 404, "authorization_not_found")
    assert journal() == [row]


def main(mode, expected):
    assert request(path="/healthz", port=9090)[0] == 200
    assert request(path="/readyz", port=9090)[0] == (503 if mode == "offline" else 200)
    assert b'service="payment"' in request(path="/metrics", port=9090)[1]
    assert request(port=9090)[0] == 404 and request(path="/readyz")[0] == 404
    if mode == "offline":
        error(request(), 503, "dependency_unavailable")
        error(request(BODY, key="offline"), 503, "dependency_unavailable")
        print("Database offline: live 200, ready 503, lookup and authorization 503.")
        return
    if mode == "baseline":
        check_concurrency(expected)
    check_decision()
    print(mode, "lookup, replay, conflicts and single stored row verified.")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run this probe with assertions enabled")
    main(*sys.argv[1:])
