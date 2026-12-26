# Catalog

Catalog assembles a city-specific listing for Circuit Harbor. It owns
product descriptions and display order. [Inventory](inventory.md) owns
locations and available units. [Pricing](pricing.md) owns the current and
list prices in USD cents. Only Catalog's database login is mounted in its
application container.

## Reproduce the checks

Run these commands from the repository root.

```sh
python -B tests/test_catalog.py -v
python -B tools/check_catalog.py
```

The first command uses loopback HTTP servers and a simulated database.
It counts calls, reverses availability rows and injects invalid batches
and timeouts. The second needs [Docker](setup.md). It starts three HTTP
services, three PostgreSQL instances and their one-time migrations in
a disposable Compose project. No host ports are published.

The [probe](../tests/catalog_probe.py) verifies the Catalog snapshot and
read-only role. It compares all 80 listings in each of eight cities with
the two owner APIs. It repeats the migration, then stops and restarts
Inventory, Pricing and catalog-db one at a time. After recovery it repeats
the full comparison. Cleanup removes the temporary project and its volumes.

## Request path

| GET on port 8080 | Calls in order |
|---|---|
| `/api/cities` | Inventory cities |
| `/api/stores?city_id=seattle` | Inventory stores |
| `/api/products?city_id=seattle` | catalog-db, Inventory availability, Pricing prices |

For a listing, Catalog reads the 80 descriptions in `sort_order` and
closes the database connection before making HTTP calls. It sends all
IDs in one batch to each service and joins the responses by product ID.
Each batch must cover the exact ID set once. Zero available units is a
valid value. A missing row fails the listing. The caller never receives
a partial list, cached prices or invented stock.

Each downstream call uses a two-second socket timeout with no retries
or redirects. The calls run sequentially and stop at the first failure.
For example, an Inventory failure prevents a Pricing call. This matters
when interpreting the observed graph during a fault. The socket timeout
applies to individual blocking operations. It does not bound DNS lookup
or impose an end-to-end deadline. The planned [client](design.md) has
its own five-second limit.

Malformed queries return 400 and an unknown city returns 404. If an
owner cannot resolve an ID from Catalog's own snapshot, the listing
returns 503. Dependency failures return 503 and timeouts return 504.
The [error code](../contracts/README.md) identifies the failure class.
For listings, the message identifies the failed dependency. The two
location routes proxy Inventory's application errors.

Port 9090 serves process health, local database readiness and service
identity. A healthy Catalog can still return 503 on browse when a
downstream service is offline. Locations remain available during a
Pricing or catalog-db outage as long as Inventory is reachable.

## Inspect a local listing

For a persistent development stack, generate local settings and start
only the browse chain. Run these commands separately from the disposable
check. The last command prints the count and first product from inside
Catalog. Gateway is a later step.

```sh
python -B tools/local_env.py
docker compose -f compose.yaml -f compose.inventory.yaml -f compose.pricing.yaml -f compose.catalog.yaml up --build --wait catalog
docker compose -f compose.yaml -f compose.inventory.yaml -f compose.pricing.yaml -f compose.catalog.yaml exec catalog python -B -c "import json, urllib.request as u; rows = json.load(u.urlopen('http://127.0.0.1:8080/api/products?city_id=seattle', timeout=5)); print(len(rows), rows[0])"
```

To stop only the browse chain and retain its data, run the following
command when no other local service needs these dependencies.

```sh
docker compose -f compose.yaml -f compose.inventory.yaml -f compose.pricing.yaml -f compose.catalog.yaml stop catalog pricing inventory catalog-db pricing-db inventory-db
```
