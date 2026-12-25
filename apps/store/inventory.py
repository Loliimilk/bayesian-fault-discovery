"""Read city and store information and aggregate available units for a batch."""
from contextlib import contextmanager
import os
import re

from http_service import ApiError, invalid, serve


def identifier(value):
    if not isinstance(value, str) or len(value) > 64 or not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", value):
        raise invalid()
    return value


def city_exists(db, city):
    if not db.execute("SELECT 1 FROM cities WHERE id = %s", (city,)).fetchone():
        raise ApiError(404, "unknown_city", "City not found.")


def routes(open_db):
    def cities(query, body):
        if query:
            raise invalid()
        with open_db() as db:
            return 200, db.execute("""
                SELECT c.id, c.name, c.region, c.timezone, count(s.id) AS store_count
                FROM cities c LEFT JOIN stores s ON s.city_id = c.id
                GROUP BY c.id ORDER BY c.name, c.id
            """).fetchall()

    def stores(query, body):
        if set(query) != {"city_id"} or len(query["city_id"]) != 1:
            raise invalid()
        city = identifier(query["city_id"][0])
        with open_db() as db:
            city_exists(db, city)
            return 200, db.execute("""
                SELECT id, city_id, name, address, hours FROM stores
                WHERE city_id = %s ORDER BY name, id
            """, (city,)).fetchall()

    def availability(query, body):
        if query or not isinstance(body, dict) or set(body) != {"city_id", "product_ids"}:
            raise invalid()
        city = identifier(body["city_id"])
        ids = body["product_ids"]
        if not isinstance(ids, list) or not 1 <= len(ids) <= 80:
            raise invalid()
        if len({identifier(sku) for sku in ids}) != len(ids):
            raise invalid()
        with open_db() as db:
            city_exists(db, city)
            # A missing row is different from a recorded quantity of zero.
            rows = db.execute("""
                SELECT p.id AS product_id, sum(q.quantity) AS available_units,
                       count(q.store_id) = count(s.id) AND count(s.id) > 0 AS complete
                FROM product_ids p LEFT JOIN stores s ON s.city_id = %s
                LEFT JOIN stock q ON q.store_id = s.id AND q.product_id = p.id
                WHERE p.id = ANY(%s)
                GROUP BY p.id ORDER BY p.id
            """, (city, ids)).fetchall()
        if len(rows) != len(ids):
            raise ApiError(404, "unknown_product", "Product not found.")
        if not all(row["complete"] for row in rows):
            raise unavailable()
        return 200, [{"product_id": r["product_id"], "available_units": r["available_units"]} for r in rows]

    return {
        ("GET", "/api/cities"): cities,
        ("GET", "/api/stores"): stores,
        ("POST", "/internal/availability"): availability,
    }


def unavailable():
    return ApiError(503, "dependency_unavailable", "A required service is unavailable.")


@contextmanager
def inventory_db():
    import psycopg
    from psycopg.rows import dict_row
    from database import connect

    try:
        with connect(host=os.environ["PGHOST"], database=os.environ["PGDATABASE"],
                     user="inventory_app", password_file="/run/secrets/inventory_app") as db:
            db.row_factory = dict_row
            yield db
    except psycopg.errors.QueryCanceled:
        raise ApiError(504, "dependency_timeout", "A required service did not respond in time.") from None
    except (OSError, psycopg.OperationalError, psycopg.errors.UndefinedTable,
            psycopg.errors.InsufficientPrivilege):
        raise unavailable() from None


def ready():
    try:
        with inventory_db() as db:
            return db.execute("SELECT 1 FROM schema_migrations WHERE version = 2").fetchone() is not None
    except ApiError:
        return False


if __name__ == "__main__":
    serve("inventory", routes(inventory_db), ready)
