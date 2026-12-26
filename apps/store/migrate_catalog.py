"""Import the display order and product descriptions owned by Catalog."""
from psycopg.types.json import Jsonb

from migration import initialize


def install(db, rows):
    db.execute("""
        CREATE TABLE public.products (
            id text PRIMARY KEY,
            sort_order integer UNIQUE NOT NULL CHECK (sort_order BETWEEN 0 AND 79),
            name text NOT NULL,
            category text NOT NULL,
            spec text NOT NULL,
            details jsonb NOT NULL,
            description text NOT NULL,
            photo_id text NOT NULL,
            rating numeric(2,1) NOT NULL CHECK (rating BETWEEN 0 AND 5),
            reviews integer NOT NULL CHECK (reviews >= 0),
            badge text
        );
        GRANT SELECT ON public.products TO catalog_app
    """)
    with db.cursor() as cur:
        cur.executemany("""
            INSERT INTO public.products
                (id, sort_order, name, category, spec, details, description, photo_id, rating, reviews, badge)
            VALUES (%(id)s, %(sort_order)s, %(name)s, %(category)s, %(spec)s, %(details)s,
                    %(description)s, %(photo_id)s, %(rating)s, %(reviews)s, %(badge)s)
        """, [{**p, "details": Jsonb(p["details"])} for p in rows["products"]])


if __name__ == "__main__":
    initialize("catalog", install)
