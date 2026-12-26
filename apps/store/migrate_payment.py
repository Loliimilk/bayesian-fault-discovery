"""Create the empty, append-only journal for simulated authorizations."""
from migration import initialize


def install(db, rows):
    if rows != {"authorizations": []}:
        raise ValueError("Payment must start with an empty journal")
    db.execute("""
        CREATE TABLE public.authorizations (
            idempotency_key text PRIMARY KEY CHECK (length(idempotency_key) BETWEEN 1 AND 128),
            fingerprint text NOT NULL CHECK (fingerprint ~ '^[0-9a-f]{64}$'),
            order_id text NOT NULL,
            amount_cents bigint NOT NULL CHECK (amount_cents > 0),
            currency text NOT NULL CHECK (currency = 'USD'),
            authorization_id text UNIQUE NOT NULL,
            status text NOT NULL CHECK (status = 'authorized')
        );
        GRANT SELECT, INSERT ON public.authorizations TO payment_app
    """)


if __name__ == "__main__":
    initialize("payment", install)
