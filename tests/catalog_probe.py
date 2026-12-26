"""Run inside the disposable Catalog container via tools/check_catalog.py."""
import hashlib
import json
import sys
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request

from catalog import catalog_db


client = build_opener(ProxyHandler({}))
BROWSE = "/api/products?city_id="
STORES = "/api/stores?city_id="
CITIES = "/api/cities"


def request(path, host="catalog", body=None, status=200, port=8080):
    data = json.dumps(body).encode() if body is not None else None
    req = Request(f"http://{host}:{port}{path}", data, {"Content-Type": "application/json"})
    try:
        response = client.open(req, timeout=8)
    except HTTPError as exc:
        response = exc
    with response:
        assert response.status == status, (path, response.status, status)
        if path == "/metrics":
            return response.read()
        return json.load(response)


def descriptions(expected):
    with catalog_db() as db:
        info = db.execute("""
            SELECT current_user AS role, current_database() AS database,
                   has_table_privilege('products', 'INSERT,UPDATE,DELETE,TRUNCATE') AS writable
        """).fetchone()
        assert info == {"role": "catalog_app", "database": "catalog", "writable": False}
        rows = db.execute("SELECT * FROM products ORDER BY sort_order").fetchall()
    for row in rows:
        row["rating"] = float(row["rating"])
    raw = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    assert len(rows) == 80 and hashlib.sha256(raw.encode()).hexdigest() == expected
    for row in rows:
        del row["sort_order"]
    return rows


def compare(expected):
    products = descriptions(expected)
    ids = [row["id"] for row in products]
    cities = request(CITIES)
    assert cities == request(CITIES, "inventory") and len(cities) == 8
    assert len({c["id"] for c in cities}) == 8 and any(c["id"] == "seattle" for c in cities)
    prices = request("/internal/prices", "pricing", {"product_ids": ids})
    amounts = {p["product_id"]: p for p in prices}
    for city in cities:
        key = city["id"]
        stores = request(STORES + key)
        assert stores == request(STORES + key, "inventory") and len(stores) == city["store_count"]
        stock = request("/internal/availability", "inventory", {"city_id": key, "product_ids": ids})
        counts = {row["product_id"]: row["available_units"] for row in stock}
        listing = request(BROWSE + key)
        assert len(listing) == len(products)
        for actual, product in zip(listing, products):
            sku = product["id"]
            price = amounts[sku]
            assert actual == {**product, "available_units": counts[sku], "price_cents": price["price_cents"],
                              "list_price_cents": price["list_price_cents"]}, (key, sku)
    for path in (STORES, BROWSE):
        assert request(path + "missing", status=404)["error"]["code"] == "unknown_city"
    print("8 cities, 640 listings match Catalog SQL, Inventory and Pricing. Snapshot verified.")


def main(mode, expected):
    request("/healthz", port=9090)
    request("/readyz", status=503 if mode == "offline" else 200, port=9090)
    assert b'service="catalog"' in request("/metrics", port=9090)
    request("/readyz", status=404)
    request(CITIES, status=404, port=9090)
    print(mode, end=": ")
    if mode in ("baseline", "recovered"):
        compare(expected)
    elif mode in ("offline", "inventory-offline", "pricing-offline"):
        error = request(BROWSE + "seattle", status=503)["error"]
        assert error["code"] == "dependency_unavailable"
        source = "Catalog database" if mode == "offline" else mode.split("-")[0].title()
        assert error["message"] == source + " is unavailable."
        for path in (CITIES, STORES + "seattle"):
            if mode == "inventory-offline":
                assert request(path, status=503)["error"]["code"] == "dependency_unavailable"
            else:
                assert request(path) == request(path, "inventory")
        print("Browse 503. Probes and location routes behaved as expected.")
    elif mode in ("repeated", "inventory-restored", "pricing-restored"):
        rows = descriptions(expected)
        assert [p["id"] for p in request(BROWSE + "seattle")] == [r["id"] for r in rows]
        print("Seattle returned 80 products in display order.")
    else:
        raise ValueError(mode)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run this probe with assertions enabled")
    main(*sys.argv[1:])
