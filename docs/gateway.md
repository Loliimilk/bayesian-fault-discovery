# API Gateway

Gateway is the only service with a host port in the local Compose stack.
It listens on `127.0.0.1:8787` by default. It exposes four JSON routes.
The [storefront](storefront.md) uses four additional GET routes.
Gateway reads the bundled files at startup and serves them locally.

## Reproduce the checks

Run from the repository root with Python 3.10 or later.

```sh
python -B tests/test_gateway.py -v
python -B tools/check_gateway.py
```

The first command uses loopback servers to check the route allowlist,
static response types, key propagation, exact JSON bytes, size boundaries
and error handling.
It counts downstream attempts even when an order times out.

The [Docker check](../tools/check_gateway.py) starts all six services
and five PostgreSQL instances in a disposable project. Docker selects
a free loopback port for this check. The client runs on the host. It
places an order before browsing, replays it, changes the request under
the same key and checks the Seattle listing. It also checks that the
application port cannot read management routes or internal files.
It compares the four served files with the checkout on disk. See the
[interactive checks](storefront.md) for the browser behavior.

The test stops Pricing inside its own project. The product listing and
a new checkout must return 503. Cities and stores must stay available,
and a previously confirmed order must remain replayable. After Pricing
restarts, all three browse responses must match their original values. The
[owner audit](reconciliation.md) must find one confirmed order, one
failed order and one authorization. Cleanup removes only the disposable
project and its volumes.

## Start a persistent local stack

Use the [Docker setup](setup.md). From the repository root, initialize
local settings and combine the base file with all six service overlays.

```sh
python -B tools/local_env.py
docker compose -f compose.yaml -f compose.inventory.yaml -f compose.pricing.yaml -f compose.catalog.yaml -f compose.payment.yaml -f compose.order.yaml -f compose.gateway.yaml up --build --wait gateway
```

To select another local port, set `BFD_GATEWAY_PORT` in the shell
before starting Compose. The host address stays on IPv4 loopback.
With the default port, open the following paths under
`http://127.0.0.1:8787`.

| Request | Upstream | Expected success |
|---|---|---|
| `GET /` | Local | 200 with the Circuit Harbor page |
| `GET /styles.css` | Local | 200 with the stylesheet |
| `GET /app.js` | Local | 200 with the browser script |
| `GET /checkout.mjs` | Local | 200 with the checkout module |
| `GET /api/cities` | Catalog | 200 with eight cities |
| `GET /api/stores?city_id=seattle` | Catalog | 200 with two stores |
| `GET /api/products?city_id=seattle` | Catalog | 200 with 80 products |
| `POST /api/orders` | Order | 201 with a confirmed receipt |

To place a simulated order, run this example in a Python shell. Rerunning
it with the same key returns the stored receipt. The request creates
persistent test data in this stack. No external payment takes place.

```python
import json
from urllib.request import Request, urlopen

body = {"city_id": "seattle", "items": [{"product_id": "summit-x", "quantity": 1}]}
headers = {"Content-Type": "application/json", "Idempotency-Key": "example-01-checkout-42"}
request = Request("http://127.0.0.1:8787/api/orders", json.dumps(body).encode(), headers)
with urlopen(request, timeout=5) as response:
    print(response.status, json.load(response))
```

To stop this project and keep its data, run the following command
when no other development session needs these containers.

```sh
docker compose -f compose.yaml -f compose.inventory.yaml -f compose.pricing.yaml -f compose.catalog.yaml -f compose.payment.yaml -f compose.order.yaml -f compose.gateway.yaml stop
```

## Boundaries and failure behavior

The [Gateway overlay](../compose.gateway.yaml) creates an edge network
shared only by Gateway, Catalog and Order. Catalog and Order also use
the backend network. Gateway has no database driver, database login
or secret mount. Its non-root process runs with a read-only filesystem.
Port 9090 is internal. Liveness and readiness check the local process
and initialized routes, so they can stay healthy during a dependency
outage. They do not measure end-to-end availability.

Gateway selects destinations from its configuration and constructs
paths from the [HTTP contract](../contracts/README.md). It accepts a
single city ID on the stores and products routes. Checkout requires
one valid, case-sensitive idempotency key and a UTF-8 JSON body of up
to 16 KiB. Only the key and JSON content type are passed as application
headers. Gateway preserves the body bytes and does not forward cookies,
client host names or arbitrary headers.

Each accepted API request makes one downstream call. The upstream socket
timeout is four seconds, below the five-second browse timeout in the storefront.
These limits apply to blocking operations and do not guarantee a
wall-clock deadline across DNS, connection setup and the full response.
Gateway relays successful and 4xx/5xx JSON responses up to 1 MiB with
their original status and body. It returns 504 on socket timeout and
503 on an unavailable service, redirect, invalid JSON reply or oversized
reply. It never follows redirects or retries checkout. A lost reply can
leave a committed payment. Preserve the client outcome and follow the
[reconciliation procedure](reconciliation.md) after traffic drains.

This binding is for a local development machine. It provides no public
Internet authentication or TLS termination.
