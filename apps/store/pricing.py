"""Authoritative product prices and pre-tax checkout quotes in US cents."""
from http_service import ApiError, invalid, product_ids, serve
from service_db import application_db, database_ready, unavailable


FREE_SHIPPING_CENTS = 5000
SHIPPING_CENTS = 599


def cart(items):
    if not isinstance(items, list) or not 1 <= len(items) <= 80:
        raise invalid()
    ids = []
    for item in items:
        if not isinstance(item, dict) or set(item) != {"product_id", "quantity"}:
            raise invalid()
        quantity = item["quantity"]
        if type(quantity) is not int or not 1 <= quantity <= 99:
            raise invalid()
        ids.append(item["product_id"])
    return dict(zip(product_ids(ids), (item["quantity"] for item in items), strict=True))


def read_prices(open_db, ids):
    with open_db() as db:
        rows = db.execute("""
            SELECT product_id, price_cents, list_price_cents
            FROM prices WHERE product_id = ANY(%s)
        """, (ids,)).fetchall()
    by_id = {row["product_id"]: row for row in rows}
    if any(sku not in by_id for sku in ids):
        raise ApiError(404, "unknown_product", "Product not found.")
    if len(rows) != len(ids):
        raise unavailable()
    return [by_id[sku] for sku in ids]


def routes(open_db):
    def prices(query, body):
        if query or not isinstance(body, dict) or set(body) != {"product_ids"}:
            raise invalid()
        return 200, read_prices(open_db, product_ids(body["product_ids"]))

    def quote(query, body):
        if query or not isinstance(body, dict) or set(body) != {"items"}:
            raise invalid()
        quantities = cart(body["items"])
        rows = read_prices(open_db, list(quantities))
        subtotal = sum(row["price_cents"] * quantities[row["product_id"]] for row in rows)
        shipping = 0 if subtotal >= FREE_SHIPPING_CENTS else SHIPPING_CENTS
        return 200, {
            "currency": "USD",
            "subtotal_cents": subtotal,
            "shipping_cents": shipping,
            "total_cents": subtotal + shipping,
        }

    return {
        ("POST", "/internal/prices"): prices,
        ("POST", "/internal/quotes"): quote,
    }


def pricing_db():
    return application_db("pricing")


if __name__ == "__main__":
    serve("pricing", routes(pricing_db), lambda: database_ready(pricing_db))
