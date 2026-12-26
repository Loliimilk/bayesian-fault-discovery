# Payment

Payment records simulated authorizations for the local Circuit Harbor
testbed. Every valid new request is approved. No funds move. The service
has no external processor, customer accounts or card data. The internal
caller is responsible for obtaining a trusted amount from Pricing.
Order will make that call in a later step.

## Reproduce the checks

Run from the repository root with Python 3.10 or later.

```sh
python -B tests/test_payment.py -v
python -B tools/check_payment.py
```

The first command exercises HTTP validation and transaction outcomes
using a simulated database. The second requires [Docker](setup.md).
It starts Payment and PostgreSQL with an empty journal in a disposable
project. No host ports are published. The application role can select
and insert decisions. It cannot update, delete or truncate them.

The [probe](../tests/payment_probe.py) holds a writer lock on one
connection and verifies that a competing request returns 409. It then
starts two identical requests together and checks that all successful
responses identify the same decision. Either request can finish first.
A second 201 is valid if the first transaction has already committed.
The test also attempts a duplicate insert directly in PostgreSQL.

The [runner](../tools/check_payment.py) compares the original row after
repeating the migration, replacing the Payment container and restarting
its database. It checks both endpoints during the database outage.
Cleanup removes the temporary project and its volume.

## Internal HTTP contract

Both operations use `/internal/authorizations` on port 8080. Send one
`Idempotency-Key` header. The key is case-sensitive and contains 1–128
ASCII characters. Start with a letter or digit. Subsequent characters
may also include a period, underscore, colon or hyphen. Keys identify
requests within this journal. Different keys are independent.

| Request | Result |
|---|---|
| POST with a new key | 201 after the simulated authorization commits |
| POST with the same key and values | 201 with the original decision and ID |
| POST with a different valid order or amount under a completed key | 409 `idempotency_conflict` |
| POST while the key is locked and no decision is visible | 409 `in_progress` |
| GET with a committed key | 200 with the stored decision |
| GET without a visible decision | 404 `authorization_not_found` |

POST accepts exactly the three [contract fields](../contracts/http.json).
Use a lowercase, hyphen-separated alphanumeric order ID of up to 64
characters, currency `USD` and a positive integer amount in cents that
fits a signed PostgreSQL bigint. Invalid input returns 400. Neither
operation accepts query parameters. GET takes no body. Responses use
`Cache-Control: no-store`. The key and fingerprint stay out of responses.

## Concurrent writers and recovery

Payment validates the fields before computing a SHA-256 fingerprint
of compact JSON with sorted keys. Reordering the fields preserves the
fingerprint. The journal stores the exact key as its primary key and
uses a separate unique authorization ID. Replays compare both the
fingerprint and the original fields.

Each writer attempts a transaction-scoped PostgreSQL advisory lock
derived from the key. A separate read at the default READ COMMITTED
isolation level checks for an existing decision. A writer can insert
only if it holds the lock and no decision exists. Commit or rollback
releases the lock. A hash collision could briefly delay an unrelated
key with a 409 response. Lookups and uniqueness use the full key.

A missing decision can still be in flight. A caller that times out
must keep the original outcome and use GET to check for a late commit.
It must never infer a failed authorization from a single 404 or issue
an automatic retry. See [reconciliation](reconciliation.md) for the
owner checks and the recovery procedure.

Port 9090 exposes liveness, local database readiness and service
identity. A database outage leaves liveness available while readiness
and both business operations return 503.

## Start a persistent local instance

```sh
python -B tools/local_env.py
docker compose -f compose.yaml -f compose.payment.yaml up --build --wait payment
docker compose -f compose.yaml -f compose.payment.yaml ps -a
```

To stop just these two services and retain their journal, run the
following command when no local caller still needs them.

```sh
docker compose -f compose.yaml -f compose.payment.yaml stop payment payment-db
```
