# Circuit Harbor service contracts

[targets.json](targets.json) fixes the meaning of each delay coordinate.
[http.json](http.json) shows one Seattle shopping session, including the
internal calls. These examples use two products and one city so you can
check each value by hand. The [experiment](../docs/design.md) uses all
80 products and sends checkout independently of browsing.

Run the checks from the repository root with Python 3.10 or later.

```sh
python -B tests/test_contracts.py -v
```

## Addressing and probes

For `store-11-v1`, use the array order in `targets.json` for every delay
vector. For example, coordinate 5 (zero-based) is Payment and coordinate
10 is its database. Delays use milliseconds. Keep zeroes for inactive
targets. Changing the order or meaning of a target requires a new profile.
The HTTP version `v1` identifies the wire contract independently of the
profile. Paths have no version prefix.

| Interface | Port | Behavior |
|---|---:|---|
| Application | 8080 | Only [Gateway](../docs/gateway.md) publishes a client port. Compose binds `127.0.0.1:8787` to `gateway:8080` by default. |
| Management | 9090 | Internal `GET /healthz`, `GET /readyz` and `GET /metrics` on each HTTP service. Never proxy these paths through Gateway. |
| PostgreSQL | 5432 | Each database uses its target name as its host. Only its listed owner has application access. |

Liveness checks the local process. Readiness checks initialization and,
for a database owner, a read-only `SELECT 1` using its own credentials.
Return 200 when ready and 503 while unavailable. Gateway has no database.
Probes never traverse downstream HTTP services, create orders or authorize
payments. A database uses process health and `pg_isready` locally. Its
owner verifies authenticated access separately.

## Reading the exchanges

Each entry in `routes` gives the method, example path, ordered service
chain (`via`), success status and response body. The first service accepts
the public request or originates the internal call. A POST includes a
JSON request body. The optional `headers` object shows required application
headers for that operation. Use UTF-8 JSON with `Content-Type: application/json`
for bodies. Proxies preserve the status, body and idempotency key.

| Public request | Destination | Successful result |
|---|---|---|
| `GET /api/cities` | Catalog → Inventory | 200, cities with store counts |
| `GET /api/stores?city_id=seattle` | Catalog → Inventory | 200, stores in that city |
| `GET /api/products?city_id=seattle` | Catalog | 200, ordered products with prices and availability |
| `POST /api/orders` | Order | 201, confirmed simulated order |

### Browse

Catalog sends product IDs once to `POST /internal/availability` with
the city and once to `POST /internal/prices`. Join the results by ID.
Inventory deliberately returns the two example rows in reverse order.
The storefront keeps Catalog's order. Each batch must return exactly
one row per requested ID or fail. A missing row cannot stand for zero.

`available_units` sums units across the city's stores. A known product
with no stock has zero units. Unknown cities and products return 404.
All prices and totals are integer USD cents. The example shows the
required listing fields. Additional presentation fields may accompany them.

### Checkout and recovery

1. Send `city_id`, a nonempty `items` array and a unique `Idempotency-Key`.
   Each item has a distinct `product_id` and an integer `quantity` from
   1 through 99. Reject client prices, duplicate IDs and invalid quantities
   with 400. The benchmark uses one unit of Summit X.
2. Order records the key and request fingerprint, checks the requested
   units through Inventory and sends the items to `POST /internal/quotes`.
   Pricing multiplies unit prices by quantities. Shipping costs 599 cents
   below a subtotal of 5,000 cents and zero otherwise. Totals exclude tax.
   An unsuccessful check or quote stops checkout before authorization.
3. Order sends the order ID, currency and total to Payment through
   `POST /internal/authorizations` with the original key. Payment records
   the simulated decision before replying. Order records confirmation
   before returning 201. The benchmark leaves inventory unchanged.
4. Both writers enforce a unique key. For an identical completed request,
   replay the stored result. A different payload returns 409
   `idempotency_conflict`. An unfinished request returns 409 `in_progress`.
   A timeout can leave the outcome unknown even after a write succeeds.
5. To reconcile, Order sends `GET /internal/authorizations` with the same
   key. Return `Cache-Control: no-store` on every lookup, including 404.
   Match order ID, amount and currency before confirming. A missing record
   may still be in flight. Never reauthorize automatically. An unresolved
   order blocks the next trial. Preserve the original client outcome.

## Errors and evidence

For an application error, return the HTTP status and a JSON object with
one `error` field. Its `code` is a stable string and its `message` is a
short explanation. The `errors` array in [http.json](http.json) gives
the application status/code pairs. The HTTP server also returns 404
`route_not_found` for an unmapped GET or POST. Clients branch on the code. On checkout, a 503 `dependency_unavailable` or 504 `dependency_timeout`
can include one optional field inside `error`, `"order_status": "failed"`.
Only Order supplies this marker, after committing a pre-authorization
failure. The same key replays the stored response. Without this marker
either status leaves the outcome uncertain, including for older records.
A client timeout without a response has no HTTP status or server error body.

The [trial manifest](run.schema.json) fixes the target order, stream
definitions, reference graph and input digests for a planned run. See
[trial evidence](../docs/trial-evidence.md) for recording and verification.

The [expected graph](../tests/fixtures/store-11-v1.graph.json) is a test
fixture. Its pairs point from caller to dependency. Browse covers six
edges and checkout covers eight. Two SQL edges overlap, leaving twelve
distinct edges. Tests compare the fixture to the exchanges, owners and
[diagram](../docs/architecture.svg). A live graph must come from deployment
configuration and observed traffic. Exclude probes and reconciliation calls.
