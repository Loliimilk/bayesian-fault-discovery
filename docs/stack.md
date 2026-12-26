# Local Compose stack

[compose.stack.yaml](../compose.stack.yaml) combines the database file and
six service overlays. The individual files remain usable for smaller checks.
Use a recent Docker Compose plugin that supports `include` with multiple
files per path. Use the same [local Linux amd64 engine](setup.md) throughout.

## Start and verify

Run from the root of a fresh checkout. Leave `BFD_GATEWAY_PORT` unset
for the standard port. The first command checks the merged configuration
without starting containers. If it rejects `include`, update Compose.

```sh
docker compose -f compose.stack.yaml config --quiet
python -B tools/local_env.py
docker compose -f compose.stack.yaml up --build --wait --wait-timeout 240 gateway
python -B tools/check_stack.py
```

The local settings command creates ten credential files on first use.
Keep them with the corresponding volumes. A rebuild preserves existing
data. Use a distinct `COMPOSE_PROJECT_NAME` and a separate checkout if
another development stack already uses this project name. If port 8787
is taken, set `BFD_GATEWAY_PORT` to a free port in the same shell for all
commands. The host address stays on IPv4 loopback.

Open `http://127.0.0.1:8787/api/products?city_id=seattle`
on the default port. Expect 80 products with Summit X first at $699.99.
The [checkout example](gateway.md) creates a simulated order.

## Connections

Only Gateway publishes a port, `127.0.0.1:8787` to container TCP 8080.
The table lists direct application calls. Each database has its own
PostgreSQL process and named volume. Internal HTTP uses TCP 8080 and SQL
uses TCP 5432. The five owners share a backend network, so access controls
also depend on [database roles](databases.md).

| Caller | HTTP destinations | PostgreSQL instance | Data volume |
|---|---|---|---|
| Gateway | Catalog, Order | None | None |
| Catalog | Inventory, Pricing | `catalog-db` | `catalog-data` |
| Order | Inventory, Pricing, Payment | `order-db` | `order-data` |
| Inventory | None | `inventory-db` | `inventory-data` |
| Pricing | None | `pricing-db` | `pricing-data` |
| Payment | None | `payment-db` | `payment-data` |

Each database must pass `pg_isready` before its initialization job starts.
Each owner waits for that job to exit successfully, its database to be
healthy and its HTTP destinations to pass `/readyz` on internal port 9090.
Gateway waits for Catalog and Order. This gives 11 long-running targets
and five completed jobs. Local readiness can stay green during an upstream
outage. Check an actual request before drawing conclusions about availability.

## Build and verification boundaries

All application roles use [one Dockerfile](../apps/store/Dockerfile.service)
and the [restricted context](../apps/store/.dockerignore) under `apps/store`.
Python and PostgreSQL use image digests. The five database clients install
binary packages from the [hash-locked requirements](../apps/store/requirements.lock).
Gateway uses only the standard library. The snapshot stage validates four
seed inputs. Each initialization image receives its own generated records
and the manifest. The six serving images omit these datasets. PostgreSQL
writes live records to volumes. Credential files live outside the build context.

[check_stack.py](../tools/check_stack.py) checks the merged connections,
startup conditions and build targets. It inspects actual health, job exits
and host bindings. It compares the full file list and SHA-256 hashes under
`/srv/store` in each running application with the checkout, including the
storefront and installed roles' lock files. This detects stale application
files, including uncommitted changes. It does not attest to the entire image,
inspect historical layers or check database contents. It makes no store requests.

To inspect status or stop the project while keeping data, use the same shell.

```sh
docker compose -f compose.stack.yaml ps --all
docker compose -f compose.stack.yaml stop
```
