"""Join ordered descriptions with one availability batch and one price batch."""
from http.client import HTTPConnection, HTTPException
import json
import os

from http_service import ApiError, identifier, invalid, serve, unique_fields
from service_db import application_db, database_ready


def unavailable(service):
    return ApiError(503, "dependency_unavailable", f"{service} is unavailable.")


def fetch(service, address, path, body=None):
    connection = HTTPConnection(*address, timeout=2)
    try:
        if body is None:
            connection.request("GET", path)
        else:
            connection.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
        with connection.getresponse() as response:
            status = response.status
            if response.headers.get_content_type() != "application/json":
                raise ValueError
            data = json.loads(response.read().decode("utf-8"), object_pairs_hook=unique_fields)
    except TimeoutError:
        raise ApiError(504, "dependency_timeout", f"{service} timed out.") from None
    except (OSError, HTTPException, ApiError, ValueError, RecursionError):
        raise unavailable(service) from None
    finally:
        connection.close()

    if status == 200 and isinstance(data, list):
        return data
    error = data.get("error") if isinstance(data, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    # Location routes proxy Inventory's application errors without rewriting them.
    if body is None and isinstance(error, dict) and isinstance(error.get("message"), str):
        if (status, code) in ((400, "invalid_request"), (404, "unknown_city"),
                              (503, "dependency_unavailable"), (504, "dependency_timeout"),
                              (500, "internal_error")):
            raise ApiError(status, code, error["message"])
    if status == 404 and service == "Inventory" and code == "unknown_city":
        raise ApiError(404, "unknown_city", "City not found.")
    if status == 504 and code == "dependency_timeout":
        raise ApiError(504, "dependency_timeout", f"{service} timed out.")
    raise unavailable(service)


def index_batch(service, rows, ids, fields):
    indexed = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"product_id", *fields}:
            raise unavailable(service)
        sku = row["product_id"]
        if not isinstance(sku, str) or sku in indexed or any(type(row[k]) is not int for k in fields):
            raise unavailable(service)
        indexed[sku] = {k: row[k] for k in fields}
    if set(indexed) != set(ids):
        raise unavailable(service)
    return indexed


def city_id(query):
    if set(query) != {"city_id"} or len(query["city_id"]) != 1:
        raise invalid()
    return identifier(query["city_id"][0])


def descriptions(open_db):
    try:
        with open_db() as db:
            return db.execute("""
                SELECT id, name, category, spec, details, description, photo_id,
                       rating::float8 AS rating, reviews, badge
                FROM products ORDER BY sort_order
            """).fetchall()
    except ApiError as exc:
        if exc.status == 504:
            raise ApiError(504, "dependency_timeout", "Catalog database timed out.") from None
        raise unavailable("Catalog database") from None


def routes(open_db, inventory, pricing):
    def cities(query, body):
        if query:
            raise invalid()
        return 200, fetch("Inventory", inventory, "/api/cities")

    def stores(query, body):
        return 200, fetch("Inventory", inventory, "/api/stores?city_id=" + city_id(query))

    def products(query, body):
        city = city_id(query)
        rows = descriptions(open_db)
        ids = [row["id"] for row in rows]
        if len(ids) != 80 or len(set(ids)) != 80:
            raise unavailable("Catalog database")

        stock = fetch("Inventory", inventory, "/internal/availability", {"city_id": city, "product_ids": ids})
        units = index_batch("Inventory", stock, ids, ("available_units",))
        if any(row["available_units"] < 0 for row in stock):
            raise unavailable("Inventory")

        amounts = fetch("Pricing", pricing, "/internal/prices", {"product_ids": ids})
        prices = index_batch("Pricing", amounts, ids, ("price_cents", "list_price_cents"))
        if any(not 0 < row["price_cents"] <= row["list_price_cents"] for row in amounts):
            raise unavailable("Pricing")
        return 200, [{**row, **units[row["id"]], **prices[row["id"]]} for row in rows]

    return {
        ("GET", "/api/cities"): cities,
        ("GET", "/api/stores"): stores,
        ("GET", "/api/products"): products,
    }


def catalog_db():
    return application_db("catalog")


if __name__ == "__main__":
    api = routes(catalog_db, (os.environ["INVENTORY_HOST"], 8080), (os.environ["PRICING_HOST"], 8080))
    serve("catalog", api, lambda: database_ready(catalog_db))
