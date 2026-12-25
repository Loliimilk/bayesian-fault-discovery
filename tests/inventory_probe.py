"""Run inside the disposable Inventory container via tools/check_inventory.py."""
from collections import Counter
import hashlib
import json
import socket
import sys
from time import monotonic
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request

from inventory import inventory_db


client = build_opener(ProxyHandler({}))


def request(path, body=None, status=200, port=8080, code=None):
    data = json.dumps(body).encode() if body is not None else None
    req = Request(f"http://inventory:{port}{path}", data, {"Content-Type": "application/json"})
    start = monotonic()
    try:
        response = client.open(req, timeout=7)
    except HTTPError as exc:
        response = exc
    except TimeoutError:
        raise SystemExit(f"Timed out on {path} after {monotonic() - start:.2f} s") from None
    with response:
        assert response.status == status, (path, response.status, status)
        if status == 503:
            print(f"{path} returned 503 in {monotonic() - start:.2f} s")
        if path == "/metrics" and status == 200:
            return response.read()
        result = json.load(response)
        if code:
            assert result["error"]["code"] == code, (path, code)
        return result


def availability(city, products, status=200, code=None):
    return request("/internal/availability", {"city_id": city, "product_ids": products}, status, code=code)


def snapshot(expected):
    with inventory_db() as db:
        rows = {
            "cities": db.execute('SELECT * FROM cities ORDER BY id COLLATE "C"').fetchall(),
            "stores": db.execute('SELECT * FROM stores ORDER BY id COLLATE "C"').fetchall(),
            "stock": db.execute('SELECT * FROM stock ORDER BY product_id COLLATE "C", store_id COLLATE "C"').fetchall(),
        }
        assert db.execute("SELECT current_user AS role").fetchone()["role"] == "inventory_app"
        for table in ("cities", "stores", "product_ids", "stock"):
            rights = db.execute("SELECT has_table_privilege(%s, 'INSERT,UPDATE,DELETE,TRUNCATE') AS writable",
                                (table,)).fetchone()
            assert not rights["writable"]
    raw = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    assert hashlib.sha256(raw.encode()).hexdigest() == expected, "Database differs from verified fixture"
    return rows


def full_check(expected):
    rows = snapshot(expected)
    stores = {s["id"]: s["city_id"] for s in rows["stores"]}
    counts = Counter(stores.values())
    products = sorted({s["product_id"] for s in rows["stock"]})
    totals = Counter()
    for s in rows["stock"]:
        totals[stores[s["store_id"]], s["product_id"]] += s["quantity"]
    assert len(products) == 80 and len(stores) == 16 and len(counts) == 8
    cities = request("/api/cities")
    assert sorted(cities, key=lambda c: c["id"]) == [
        {**c, "store_count": counts[c["id"]]} for c in rows["cities"]
    ]
    for city in counts:
        actual = request("/api/stores?city_id=" + city)
        assert sorted(actual, key=lambda s: s["id"]) == [s for s in rows["stores"] if s["city_id"] == city]
        result = availability(city, products[::-1])
        assert len(result) == len(products)
        assert {r["product_id"]: r["available_units"] for r in result} == {
            sku: totals[city, sku] for sku in products
        }
    request("/api/stores?city_id=unknown", status=404, code="unknown_city")
    availability("unknown", ["summit-x"], 404, "unknown_city")
    availability("seattle", ["summit-x", "missing"], 404, "unknown_product")
    availability("seattle", ["summit-x", "summit-x"], 400, "invalid_request")
    for _ in range(10):
        assert availability("seattle", ["summit-x"]) == [{"product_id": "summit-x", "available_units": 3}]
    snapshot(expected)
    print("8 cities, 16 stores, 640 totals verified against SQL. Snapshot unchanged after reads.")


def main(mode, expected):
    if mode == "offline":
        start = monotonic()
        try:
            socket.getaddrinfo("inventory-db", 5432)
        except socket.gaierror:
            print(f"Stopped database name lookup failed in {monotonic() - start:.2f} s")
    request("/healthz", port=9090)
    request("/readyz", status=503 if mode == "offline" else 200, port=9090)
    assert b"store_service_info" in request("/metrics", port=9090)
    request("/readyz", status=404)
    request("/api/cities", port=9090, status=404)
    if mode in ("baseline", "recovered"):
        full_check(expected)
    elif mode == "zero":
        assert availability("seattle", ["summit-x"]) == [{"product_id": "summit-x", "available_units": 0}]
    elif mode in ("incomplete", "offline"):
        availability("seattle", ["summit-x"], 503, "dependency_unavailable")
    elif mode == "restored":
        snapshot(expected)
    else:
        raise ValueError(mode)
    print(mode, "OK")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run this probe with assertions enabled")
    main(*sys.argv[1:])
