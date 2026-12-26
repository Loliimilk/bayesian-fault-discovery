# Pricing

Pricing owns the current and list prices for 80 products. Catalog can
request both prices in a batch. Order can ask for a pre-tax quote using
product IDs and quantities alone. Pricing reads only its own PostgreSQL
database. It never accepts a price, discount or shipping fee from a caller.

## Reproduce the checks

Run from the repository root with Python 3.10 or later.

```sh
python -B tests/test_pricing.py -v
python -B tools/check_pricing.py
```

The first command runs local HTTP tests with a simulated database.
The [integration check](../tools/check_pricing.py) requires a local
[Docker engine](setup.md). It starts an isolated copy of Pricing and
PostgreSQL, checks all 80 price pairs against SQL and the pinned snapshot,
and requests a single-item quote for each product.

The test changes the price of Cadence Go by one cent in the disposable
database, repeats the migration, checks the boundary and restores the
original price. The source fixture stays unchanged. After a database
outage the test repeats the comparison and verifies the snapshot hash.
Cleanup removes the temporary project and its volume.

## Prices and quotes

Both operations accept UTF-8 JSON on port 8080. See the [request and
response examples](../contracts/http.json) for the exact field names.

| Endpoint | Input | Result |
|---|---|---|
| `POST /internal/prices` | 1–80 distinct `product_ids` | Current and list prices in request order |
| `POST /internal/quotes` | 1–80 distinct items with `product_id` and integer `quantity` from 1 to 99 | USD subtotal, shipping and total in cents |

Pricing multiplies each current price by its quantity and sums the line
totals. The list price is for display. A markdown is already reflected
in the current price. All arithmetic uses integer cents, so there is no
fractional-cent rounding. Shipping applies once to the entire cart.

| Example | Subtotal | Shipping | Total before tax |
|---|---:|---:|---:|
| One Cadence Go | $49.99 | $5.99 | $55.98 |
| One Cadence Go at the test boundary | $50.00 | $0.00 | $50.00 |
| Two Cadence Go units | $99.98 | $0.00 | $99.98 |
| Two Summit X phones | $1,399.98 | $0.00 | $1,399.98 |

Invalid input returns 400. A single unknown ID rejects the entire
request with 404. When the database is unavailable both operations
return 503 without prices or a quote. On port 9090, `/healthz` checks
the process and `/readyz` checks authenticated access to migration 2.

## Run a persistent instance

Follow the [database setup](databases.md) for credential handling.
The [Compose overlay](../compose.pricing.yaml) adds two build targets
from the [shared Dockerfile](../apps/store/Dockerfile.service). The
one-time migration imports only Pricing's verified snapshot. The
long-running service receives only the read-only `pricing_app` login.

```sh
python -B tools/local_env.py
docker compose -f compose.yaml -f compose.pricing.yaml up --build --wait pricing
docker compose -f compose.yaml -f compose.pricing.yaml ps -a
```

To try a quote without publishing ports, enter the container's Python shell.

```sh
docker compose -f compose.yaml -f compose.pricing.yaml exec pricing python -B
```

```python
import json
from urllib.request import Request, urlopen

body = {"items": [{"product_id": "summit-x", "quantity": 2}]}
request = Request("http://127.0.0.1:8080/internal/quotes",
                  json.dumps(body).encode(), {"Content-Type": "application/json"})
with urlopen(request, timeout=5) as response:
    print(json.load(response))

exit()
```

Use `docker compose -f compose.yaml -f compose.pricing.yaml stop pricing pricing-db`
to stop just Pricing and its database while retaining the volume.
