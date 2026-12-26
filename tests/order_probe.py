"""Exercise checkout from the disposable Order container without Gateway or Catalog."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import sys
from threading import Barrier, Event, Thread

from http_service import KeyedRoute, handler_for
from order import OrderJournal, order_db, routes


KEY = "checkout-1"
BODY = {"city_id": "seattle", "items": [{"product_id": "summit-x", "quantity": 1}]}
ORDERS = "/api/orders"
AUTH = "/internal/authorizations"
QUOTE = {"currency": "USD", "subtotal_cents": 69999, "shipping_cents": 0, "total_cents": 69999}


def request(key, body=BODY, address=("order", 8080), path=ORDERS):
    client = HTTPConnection(*address, timeout=12)
    try:
        headers = {"Idempotency-Key": key, "Content-Type": "application/json"}
        data = json.dumps(body) if body is not None else None
        client.request("POST" if data else "GET", path, data, headers)
        with client.getresponse() as response:
            assert response.getheader("Cache-Control") == "no-store"
            raw = response.read()
            return response.status, raw if path == "/metrics" else json.loads(raw)
    finally:
        client.close()


def lookup(key):
    return request(key, None, ("payment", 8080), AUTH)


def error(reply, status, code):
    assert reply[0] == status and reply[1]["error"]["code"] == code, reply


def journal():
    with order_db() as db:
        rows = db.execute("SELECT * FROM orders").fetchall()
    return {row["idempotency_key"]: row for row in rows}


@contextmanager
def local_server(api):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler_for(api)) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield server.server_address
        finally:
            server.shutdown()
            thread.join()


def lost_reply():
    # A test-only relay withholds the real Payment reply after the commit.
    release = Event()
    replies = []

    @KeyedRoute
    def relay(query, body, key):
        row = journal()[key]
        assert row["status"] == "pending" and row["quote"] == QUOTE
        reply = request(key, body, ("payment", 8080), AUTH)
        replies.append(reply)
        release.wait(10)
        return reply

    with local_server({("POST", AUTH): relay}) as address:
        api = routes(OrderJournal(order_db), ("inventory", 8080), ("pricing", 8080), address)
        with local_server(api) as local:
            try:
                error(request("lost-reply", address=local), 504, "dependency_timeout")
                assert len(replies) == 1 and replies[0][0] == 201
                assert lookup("lost-reply") == (200, replies[0][1])
                error(request("lost-reply", address=local), 409, "in_progress")
                assert len(replies) == 1
            finally:
                release.set()
    print("Payment committed, Order timed out (504). Replay: 409. One authorization call.")


def baseline(expected):
    assert journal() == {} and hashlib.sha256(b"[]\n").hexdigest() == expected
    error(request("forged", {**BODY, "total_cents": 1}), 400, "invalid_request")
    assert not journal()
    gate = Barrier(2, timeout=8)

    def send():
        gate.wait()
        return request(KEY)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(send) for _ in range(2)]
        replies = [future.result() for future in futures]
    decisions = [body for status, body in replies if status == 201]
    assert decisions and all(row == decisions[0] for row in decisions)
    for reply in replies:
        if reply[0] != 201:
            error(reply, 409, "in_progress")
    assert len(journal()) == 1 and request(KEY) == (201, decisions[0])
    error(request(KEY, {**BODY, "city_id": "boston"}), 409, "idempotency_conflict")
    print("Concurrent checkout statuses:", [r[0] for r in replies], "One order. Total: 69999 cents.")
    shortage = {"city_id": "seattle", "items": [{"product_id": "summit-x", "quantity": 4}]}
    error(request("short", shortage), 409, "insufficient_stock")
    error(request("missing", {**BODY, "city_id": "missing"}), 404, "unknown_city")
    for key in ("forged", "short", "missing"):
        error(lookup(key), 404, "authorization_not_found")
    lost_reply()


def verify_originals():
    rows = journal()
    confirmed = rows[KEY]
    assert confirmed["status"] == "confirmed" and confirmed["quote"] == QUOTE
    assert confirmed["request"] == BODY
    response = {**QUOTE, "order_id": confirmed["order_id"], "status": "confirmed"}
    assert request(KEY) == (201, response)
    assert lookup(KEY) == (200, {
        "order_id": confirmed["order_id"], "authorization_id": confirmed["authorization_id"],
        "currency": "USD", "amount_cents": 69999, "status": "authorized",
    })
    pending = rows["lost-reply"]
    assert pending["status"] == "pending" and pending["authorization_id"] is None
    assert lookup("lost-reply")[1]["order_id"] == pending["order_id"]
    error(request("lost-reply"), 409, "in_progress")
    assert journal() == rows


def main(mode, expected):
    def admin(path):
        return request(KEY, None, ("order", 9090), path)

    assert admin("/healthz")[0] == 200
    assert admin("/readyz")[0] == (503 if mode == "offline" else 200)
    assert b'service="order"' in admin("/metrics")[1]
    assert request(KEY, None, path="/readyz")[0] == 404
    assert request(KEY, address=("order", 9090))[0] == 404
    if mode == "offline":
        error(request(mode), 503, "dependency_unavailable")
        error(lookup(mode), 404, "authorization_not_found")
        print("Order database offline: live 200, ready 503, checkout 503, no payment.")
        return
    if mode.endswith("-offline"):
        error(request(mode), 503, "dependency_unavailable")
        assert request(KEY)[0] == 201
        if mode == "payment-offline":
            assert journal()[mode]["status"] == "pending"
            error(request(mode), 409, "in_progress")
        else:
            assert journal()[mode]["status"] == "failed"
            error(lookup(mode), 404, "authorization_not_found")
        print(mode, "503, stored success still replayable.")
        return
    if mode == "baseline":
        baseline(expected)
    if mode.endswith("-restored"):
        failed_key = mode.replace("-restored", "-offline")
        if mode == "payment-restored":
            error(request(failed_key), 409, "in_progress")
        else:
            error(request(failed_key), 503, "dependency_unavailable")
        error(lookup(failed_key), 404, "authorization_not_found")
        assert request(mode)[0] == 201
    verify_originals()
    print(mode, "confirmed and unresolved decisions verified.")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run this probe with assertions enabled")
    main(*sys.argv[1:])
