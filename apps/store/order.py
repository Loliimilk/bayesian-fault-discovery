"""Coordinate checkout without holding a SQL transaction across a network call."""
from hashlib import sha256
import json
import os
from uuid import uuid4

from cart import cart
from downstream import exchange, index_batch, unavailable
from http_service import ApiError, KeyedRoute, identifier, invalid, serve
from service_db import application_db, database_ready


def in_progress():
    return ApiError(409, "in_progress", "This request is still in progress.")


class OrderJournal:
    def __init__(self, open_db):
        self.open_db = open_db

    def claim(self, key, body):
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
        digest = sha256(canonical.encode()).hexdigest()
        with self.open_db() as db:
            created = db.execute("""
                INSERT INTO orders (idempotency_key, order_id, fingerprint, request, status)
                VALUES (%s, %s, %s, %s::jsonb, 'checking')
                ON CONFLICT (idempotency_key) DO NOTHING RETURNING order_id
            """, (key, "order-" + uuid4().hex, digest, canonical)).fetchone()
            if created:
                return created["order_id"], None
            previous = db.execute("""
                SELECT fingerprint, request, http_status, response
                FROM orders WHERE idempotency_key = %s
            """, (key,)).fetchone()
        if previous is None:
            raise unavailable("Order database")
        if previous["fingerprint"] != digest or previous["request"] != body:
            raise ApiError(409, "idempotency_conflict", "This key belongs to a different request.")
        if previous["http_status"] is None:
            raise in_progress()
        return None, (previous["http_status"], previous["response"])

    def update(self, statement, params):
        with self.open_db() as db:
            if db.execute(statement, params).rowcount != 1:
                raise in_progress()

    def fail(self, order_id, error):
        self.update("""
            UPDATE orders SET status = 'failed', http_status = %s, response = %s::jsonb
            WHERE order_id = %s AND status = 'checking'
        """, (error.status, json.dumps(error.body), order_id))

    def pending(self, order_id, quote):
        self.update("""
            UPDATE orders SET status = 'pending', quote = %s::jsonb
            WHERE order_id = %s AND status = 'checking'
        """, (json.dumps(quote), order_id))

    def confirm(self, key, order_id, authorization_id, quote):
        self.update("""
            UPDATE orders SET status = 'confirmed', authorization_id = %s,
                              http_status = 201, response = %s::jsonb
            WHERE idempotency_key = %s AND order_id = %s
              AND status = 'pending' AND quote = %s::jsonb
        """, (authorization_id, json.dumps(confirmation(order_id, quote)), key, order_id, json.dumps(quote)))


def post(service, address, path, body, key=None):
    status, data = exchange(service, address, path, body, key)
    if status == (201 if service == "Payment" else 200):
        return data
    error = data.get("error") if isinstance(data, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    if status == 504:
        raise ApiError(504, "dependency_timeout", f"{service} timed out.")
    if service == "Inventory" and status == 404:
        if code == "unknown_city":
            raise ApiError(404, code, "City not found.")
        if code == "unknown_product":
            raise ApiError(404, code, "Product not found.")
    if service == "Payment" and status == 409:
        if code == "in_progress":
            raise in_progress()
        if code == "idempotency_conflict":
            raise ApiError(409, code, "This key belongs to a different request.")
    raise unavailable(service)


def check_stock(inventory, city, quantities):
    ids = list(quantities)
    rows = post("Inventory", inventory, "/internal/availability", {"city_id": city, "product_ids": ids})
    if not isinstance(rows, list):
        raise unavailable("Inventory")
    units = index_batch("Inventory", rows, ids, ("available_units",))
    if any(row["available_units"] < 0 for row in rows):
        raise unavailable("Inventory")
    if any(units[sku]["available_units"] < quantity for sku, quantity in quantities.items()):
        raise ApiError(409, "insufficient_stock", "This item is unavailable in the requested quantity.")


def validate_quote(data):
    fields = ("subtotal_cents", "shipping_cents", "total_cents")
    if (not isinstance(data, dict) or set(data) != {"currency", *fields} or data["currency"] != "USD"
            or any(type(data[k]) is not int or data[k] < 0 for k in fields)
            or not data["subtotal_cents"] or data["total_cents"] > 2**63 - 1
            or data["total_cents"] != data["subtotal_cents"] + data["shipping_cents"]):
        raise unavailable("Pricing")
    return data


def payment_request(order_id, quote):
    return {"order_id": order_id, "currency": quote["currency"], "amount_cents": quote["total_cents"]}


def verified_authorization(data, order_id, quote):
    body = payment_request(order_id, quote)
    if (not isinstance(data, dict) or set(data) != {*body, "status", "authorization_id"}
            or data["status"] != "authorized" or type(data["amount_cents"]) is not int
            or any(data[k] != value for k, value in body.items())):
        raise unavailable("Payment")
    try:
        return identifier(data["authorization_id"])
    except ApiError:
        raise unavailable("Payment") from None


def authorize(payment, key, order_id, quote):
    body = payment_request(order_id, quote)
    data = post("Payment", payment, "/internal/authorizations", body, key)
    return verified_authorization(data, order_id, quote)


def confirmation(order_id, quote):
    return {"order_id": order_id, "status": "confirmed", **quote}


def routes(journal, inventory, pricing, payment):
    @KeyedRoute
    def checkout(query, body, key):
        if query or not isinstance(body, dict) or set(body) != {"city_id", "items"}:
            raise invalid()
        city = identifier(body["city_id"])
        quantities = cart(body["items"])
        order_id, replay = journal.claim(key, body)
        if replay is not None:
            return replay
        try:
            check_stock(inventory, city, quantities)
            quote = validate_quote(post("Pricing", pricing, "/internal/quotes", {"items": body["items"]}))
        except ApiError as error:
            # A bare 503/504 can also mean Payment already acted. Only expose
            # this marker if saving the pre-authorization failure succeeds.
            if error.status in (503, 504):
                error.body["error"]["order_status"] = "failed"
            journal.fail(order_id, error)
            raise

        # After this commit even a lost reply must never trigger another POST.
        journal.pending(order_id, quote)
        authorization_id = authorize(payment, key, order_id, quote)
        journal.confirm(key, order_id, authorization_id, quote)
        return 201, confirmation(order_id, quote)

    return {("POST", "/api/orders"): checkout}


def order_db():
    return application_db("order")


if __name__ == "__main__":
    api = routes(OrderJournal(order_db), (os.environ["INVENTORY_HOST"], 8080),
                 (os.environ["PRICING_HOST"], 8080), (os.environ["PAYMENT_HOST"], 8080))
    serve("order", api, lambda: database_ready(order_db))
