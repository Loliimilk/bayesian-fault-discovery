"""Create Inventory tables and import the pinned location and stock data once."""
from migration import initialize


def install(db, rows):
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


if __name__ == "__main__":
    initialize("inventory", install)
