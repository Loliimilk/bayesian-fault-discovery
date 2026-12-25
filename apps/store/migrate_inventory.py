"""Apply Inventory version 2 and its verified initial state in one transaction."""
import hashlib
import json
import os
from pathlib import Path

from database import connect


def migrate(db, rows):
    identity = db.execute("""
        SELECT datname, pg_get_userbyid(datdba) FROM pg_database
        WHERE datname = current_database()
    """).fetchone()
    if identity != ("inventory", "inventory_owner"):
        raise RuntimeError("Unexpected Inventory database or owner")
    db.execute("SET LOCAL ROLE inventory_owner")
    db.execute("LOCK TABLE public.schema_migrations IN EXCLUSIVE MODE")
    versions = db.execute("SELECT version FROM public.schema_migrations ORDER BY version").fetchall()
    if versions == [(1,), (2,)]:
        return False
    if versions != [(1,)]:
        raise RuntimeError("Unsupported Inventory migration history")

    db.execute("""
        CREATE TABLE public.cities (
            id text PRIMARY KEY, name text NOT NULL, region text NOT NULL, timezone text NOT NULL
        );
        CREATE TABLE public.stores (
            id text PRIMARY KEY, city_id text NOT NULL REFERENCES public.cities,
            name text NOT NULL, address text NOT NULL, hours text NOT NULL
        );
        CREATE INDEX stores_city ON public.stores (city_id);
        CREATE TABLE public.product_ids (id text PRIMARY KEY);
        CREATE TABLE public.stock (
            product_id text NOT NULL REFERENCES public.product_ids,
            store_id text NOT NULL REFERENCES public.stores,
            quantity integer NOT NULL CHECK (quantity >= 0),
            PRIMARY KEY (product_id, store_id)
        );
        GRANT SELECT ON public.cities, public.stores, public.product_ids, public.stock TO inventory_app
    """)
    with db.cursor() as cur:
        cur.executemany("INSERT INTO public.cities (id, name, region, timezone) "
                        "VALUES (%(id)s, %(name)s, %(region)s, %(timezone)s)", rows["cities"])
        cur.executemany("INSERT INTO public.stores (id, city_id, name, address, hours) "
                        "VALUES (%(id)s, %(city_id)s, %(name)s, %(address)s, %(hours)s)", rows["stores"])
        ids = sorted({row["product_id"] for row in rows["stock"]})
        cur.executemany("INSERT INTO public.product_ids (id) VALUES (%s)", [(sku,) for sku in ids])
        cur.executemany("INSERT INTO public.stock (product_id, store_id, quantity) "
                        "VALUES (%(product_id)s, %(store_id)s, %(quantity)s)", rows["stock"])
    db.execute("INSERT INTO public.schema_migrations (version) VALUES (2)")
    return True


if __name__ == "__main__":
    raw = Path("inventory.json").read_bytes()
    manifest = json.loads(Path("manifest.json").read_bytes())
    if hashlib.sha256(raw).hexdigest() != manifest["owners"]["inventory"]["sha256"]:
        raise SystemExit("Inventory fixture checksum mismatch")
    with connect(host=os.environ["PGHOST"], database=os.environ["PGDATABASE"],
                 user="postgres", password_file="/run/secrets/inventory_admin") as connection:
        changed = migrate(connection, json.loads(raw))
    print("Inventory migration 2 applied." if changed else "Inventory migration 2 already applied.")
