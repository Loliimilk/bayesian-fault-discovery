# Order

Order coordinates checkout independently of browsing. It reads no
Catalog data. It checks quantities with [Inventory](inventory.md), gets
a server-side quote from [Pricing](pricing.md) and requests a simulated
authorization from [Payment](payment.md). Each service accesses its own
PostgreSQL database. The testbed deliberately leaves stock unchanged.

## Reproduce the checks

Run from the repository root with Python 3.10 or later.

```sh
python -B tests/test_order.py -v
python -B tools/check_order.py
```

The first command tests the HTTP exchanges and commit boundaries using
loopback peers and a simulated journal. The second requires [Docker](setup.md).
It starts four services and four databases in an isolated project with
no published host ports. Neither Catalog nor Gateway is required.

The [probe](../tests/order_probe.py) races two requests with one key,
checks the saved order against Payment and exercises replay, conflicting
requests, forged prices and insufficient stock. It stops each dependency
in turn, checks recovery with fresh keys and verifies the original rows
after a migration rerun, service replacement and database restart.
The runner removes its disposable volumes on exit.

For the lost-reply case the probe runs a second instance of the same
Order handler on loopback inside the test container. It uses the same
database and services. A test-only relay forwards the authorization to
Payment and holds the successful reply past Order's socket timeout.
The probe verifies a 504, a committed authorization, a pending order
and exactly one outbound authorization call even after a duplicate
checkout. This exercises an ambiguous outcome without a production
fault switch or an external payment processor.

## Checkout contract

Send `POST /api/orders` on port 8080 with JSON and one
[Idempotency-Key](payment.md) header. See the [example](../contracts/http.json).
Supply only a city ID and 1–80 distinct items. Each item contains a
product ID and an integer quantity from 1 through 99. Order rejects
client prices, unexpected fields and query parameters with 400 before
claiming a key. The benchmark uses one Summit X in Seattle for $699.99.

The journal stores the exact key, a generated order ID, the validated
request and a SHA-256 fingerprint of compact JSON with sorted object
keys. Item array order is significant. The primary key prevents two
writers from owning the same request. Replays compare both the fields
and fingerprint. Changing the payload under the same key returns
409 `idempotency_conflict`.

| Durable state | Meaning | Same request and key |
|---|---|---|
| `checking` | Order claimed the key before contacting Inventory. | 409 `in_progress` |
| `failed` | Stock or quote check failed before authorization. | Stored error status and body |
| `pending` | The quote is committed. Payment may already have decided. | 409 `in_progress` |
| `confirmed` | Authorization ID and final response are committed. | Stored 201 and body |

Order makes one availability request for the entire cart. A missing
row is a dependency error. A known shortage returns 409
`insufficient_stock`. Unknown cities or products reported by Inventory
return 404. Order validates the quote's currency, integer cents and
arithmetic before committing it. Only Pricing determines delivery fees.

Order sends its ID, USD total and original key to Payment once. It checks
the returned order ID, currency, amount, authorization ID and decision.
Only a matching authorization followed by a successful local commit
can produce 201. Each state change uses a short transaction with a
guard on the previous state. No transaction spans an HTTP request.

## Failure boundaries

Downstream calls are sequential, with no redirects or automatic retries.
The two-second timeout applies to socket operations, not the complete
checkout. The [storefront](storefront.md) has its own five-second limit.
A dependency failure normally returns 503 and a downstream timeout
returns 504. For a committed Inventory or Pricing failure with HTTP 503 or 504,
Order includes `error.order_status` set to `failed` in its stored reply.
A client can start a new attempt after this definitive rejection. Errors
during Payment or while saving a result never carry this marker.
A failure to persist a result can leave the earlier state
visible. Even if Payment was unreachable, a pending key stays blocked
until the outcome can be established.

Order does not coordinate a distributed transaction. An interruption
can leave a checking or pending row. Do not retry an uncertain payment
under a fresh key. Readiness on port 9090 checks only the local database.
It cannot establish that all orders have settled. After traffic drains,
run [reconciliation](reconciliation.md) to check both journals and
recover matching pending orders.

## Start a persistent local instance

```sh
python -B tools/local_env.py
docker compose -f compose.yaml -f compose.inventory.yaml -f compose.pricing.yaml -f compose.payment.yaml -f compose.order.yaml up --build --wait order
```

To stop only Order and its database while keeping the journal and
shared dependencies available, run the following command.

```sh
docker compose -f compose.yaml -f compose.inventory.yaml -f compose.pricing.yaml -f compose.payment.yaml -f compose.order.yaml stop order order-db
```
