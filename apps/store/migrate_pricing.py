"""Create the Pricing tables and import the pinned USD price pairs once."""
from migration import initialize


def install(db, rows):
    db.execute("""
        CREATE TABLE public.prices (
            product_id text PRIMARY KEY,
            price_cents integer NOT NULL CHECK (price_cents > 0),
            list_price_cents integer NOT NULL CHECK (list_price_cents >= price_cents)
        );
        GRANT SELECT ON public.prices TO pricing_app
    """)
    with db.cursor() as cur:
        cur.executemany("""
            INSERT INTO public.prices (product_id, price_cents, list_price_cents)
            VALUES (%(product_id)s, %(price_cents)s, %(list_price_cents)s)
        """, rows["prices"])


if __name__ == "__main__":
    initialize("pricing", install)
