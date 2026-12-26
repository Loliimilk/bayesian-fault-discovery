"""Initialize the Order journal from the empty owner snapshot."""
from migration import initialize


def install(db, rows):
    if rows != {"orders": []}:
        raise ValueError("Order must start with an empty journal")
    db.execute("""
        CREATE TABLE public.orders (
            idempotency_key text PRIMARY KEY CHECK (length(idempotency_key) BETWEEN 1 AND 128),
            order_id text UNIQUE NOT NULL,
            fingerprint text NOT NULL CHECK (fingerprint ~ '^[0-9a-f]{64}$'),
            request jsonb NOT NULL,
            status text NOT NULL CHECK (status IN ('checking', 'failed', 'pending', 'confirmed')),
            quote jsonb,
            authorization_id text UNIQUE,
            http_status integer,
            response jsonb,
            CHECK ((status IN ('pending', 'confirmed')) = (quote IS NOT NULL)),
            CHECK ((status = 'confirmed') = (authorization_id IS NOT NULL)),
            CHECK ((status IN ('failed', 'confirmed')) = (response IS NOT NULL)),
            CHECK ((status IN ('failed', 'confirmed')) = (http_status IS NOT NULL)),
            CHECK (status <> 'confirmed' OR http_status = 201),
            CHECK (status <> 'failed' OR http_status IN (404, 409, 503, 504))
        );
        GRANT SELECT, INSERT ON public.orders TO order_app;
        GRANT UPDATE (status, quote, authorization_id, http_status, response)
            ON public.orders TO order_app
    """)


if __name__ == "__main__":
    initialize("order", install)
