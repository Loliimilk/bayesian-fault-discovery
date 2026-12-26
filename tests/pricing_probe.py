"""Runs inside the temporary Pricing container via tools/check_pricing.py."""
import hashlib
import json
import sys
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request

from pricing import pricing_db


client = build_opener(ProxyHandler({}))
PRICES = "/internal/prices"
QUOTES = "/internal/quotes"


def request(path, body=None, status=200, code=None, port=8080):
    data = json.dumps(body).encode() if body is not None else None
    req = Request(f"http://pricing:{port}{path}", data, {"Content-Type": "application/json"})
    try:
        response = client.open(req, timeout=7)
    except HTTPError as exc:
        response = exc
    with response:
        assert response.status == status, (path, response.status, status)
        if path == "/metrics":
            return response.read()
        result = json.load(response)
        if code:
            assert result["error"]["code"] == code and set(result) == {"error"}
        return result


def cart(*lines):
    return {"items": [{"product_id": sku, "quantity": qty} for sku, qty in lines]}


def snapshot(expected):
    with pricing_db() as db:
        info = db.execute("""
            SELECT current_user AS role,
                   has_table_privilege('prices', 'INSERT,UPDATE,DELETE,TRUNCATE') AS writable
        """).fetchone()
        assert info == {"role": "pricing_app", "writable": False}
        rows = db.execute('SELECT * FROM prices ORDER BY product_id COLLATE "C"').fetchall()
    raw = json.dumps(rows, sort_keys=True, separators=(",", ":")) + "\n"
    assert len(rows) == 80 and hashlib.sha256(raw.encode()).hexdigest() == expected
    return rows


def compare(expected):
    rows = snapshot(expected)
    ids = [row["product_id"] for row in reversed(rows)]
    result = request(PRICES, {"product_ids": ids})
    assert result == rows[::-1], "Batch differs from SQL"
    for row in rows:
        cents = row["price_cents"]
        delivery = 599 if cents < 5000 else 0
        assert request(QUOTES, cart((row["product_id"], 1))) == {
            "currency": "USD", "subtotal_cents": cents, "shipping_cents": delivery,
            "total_cents": cents + delivery,
        }
    assert request(QUOTES, cart(("summit-x", 2), ("cadence-go", 1)))["total_cents"] == 144997
    assert request(QUOTES, cart(("cadence-go", 2)))["total_cents"] == 9998
    request(PRICES, {"product_ids": ["summit-x", "missing"]}, 404, "unknown_product")
    request(QUOTES, cart(("summit-x", 1), ("missing", 1)), 404, "unknown_product")
    forged = cart(("summit-x", 1))
    forged["items"][0]["price_cents"] = 1
    request(QUOTES, forged, 400, "invalid_request")
    snapshot(expected)
    print("80 price pairs and 80 single-item quotes match SQL. Snapshot unchanged.")


def main(mode, expected):
    request("/healthz", port=9090)
    request("/readyz", status=503 if mode == "offline" else 200, port=9090)
    assert b'service="pricing"' in request("/metrics", port=9090)
    request("/readyz", status=404)
    request(PRICES, {"product_ids": ["summit-x"]}, status=404, port=9090)
    item = cart(("cadence-go", 1))
    if mode == "offline":
        request(QUOTES, item, 503, "dependency_unavailable")
        request(PRICES, {"product_ids": ["cadence-go"]}, 503, "dependency_unavailable")
        print("Offline: liveness 200, readiness and both business endpoints 503.")
        return
    if mode in ("baseline", "recovered"):
        compare(expected)
    elif mode == "restored":
        snapshot(expected)
    elif mode != "threshold":
        raise ValueError(mode)
    amount, shipping = (5000, 0) if mode == "threshold" else (4999, 599)
    quote = request(QUOTES, item)
    assert quote == {"currency": "USD", "subtotal_cents": amount, "shipping_cents": shipping,
                     "total_cents": amount + shipping}
    print(mode, quote)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run this probe with assertions enabled")
    main(*sys.argv[1:])
