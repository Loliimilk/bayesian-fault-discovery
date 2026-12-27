# Inventory

Inventory answers one question for checkout and browsing. How many units
of each requested product are available across all stores in a city?
Only Inventory reads its database. It has no price or order data.

## Run the checks

Run from the repository root. The first command uses a loopback HTTP
server and a simulated database. The second requires [Docker](setup.md).

```sh
python -B tests/test_inventory.py -v
python -B tools/check_inventory.py
```

The [integration check](../tools/check_inventory.py) creates a disposable
project with fresh credentials. It compares all eight cities, sixteen
stores and 640 city/product totals with SQL. It then changes two stock
rows, checks a repeat migration, removes one row and restores the snapshot.
Finally it stops the temporary database, checks the failure responses,
restarts it and repeats the full comparison. Cleanup targets only the
temporary project. No host port or local PostgreSQL installation is needed.

## Run Inventory locally

Use the [database setup](databases.md) for credential handling. The
[Inventory overlay](../compose.inventory.yaml) adds the service and a
one-time migration to the database definitions. Select the service by name
to start only its dependencies on a fresh project.

```sh
python -B tools/local_env.py
docker compose -f compose.yaml -f compose.inventory.yaml up --build --wait inventory
docker compose -f compose.yaml -f compose.inventory.yaml ps -a
```

The [migration](../apps/store/migrate_inventory.py) checks database identity,
assumes the Inventory owner role and applies version 2 in a transaction.
It imports the verified [snapshot](../apps/store/README.md) once. A successful
`inventory-init` exits with status 0. Repeating the migration leaves existing
records intact. The long-running service receives only the read-only
`inventory_app` login. Its image contains no seed files or migration code.

To try a read without publishing ports, enter the container's Python shell.

```sh
docker compose -f compose.yaml -f compose.inventory.yaml exec inventory python -B
```

```python
import json
from urllib.request import Request, urlopen

body = {"city_id": "seattle", "product_ids": ["summit-x", "summit-mini"]}
request = Request("http://127.0.0.1:8080/internal/availability",
                  json.dumps(body).encode(), {"Content-Type": "application/json"})
with urlopen(request, timeout=5) as response:
    print(json.load(response))

exit()
```

Expect three units of Summit X and two of Summit Mini. Match by product ID.
To stop just Inventory and its database while retaining the volume, run
`docker compose -f compose.yaml -f compose.inventory.yaml stop inventory inventory-db`.

## API behavior

| Request on port 8080 | Response |
|---|---|
| `GET /api/cities` | Cities and store counts |
| `GET /api/stores?city_id=seattle` | Stores in Seattle |
| `POST /internal/availability` | One aggregate per product ID, ordered by ID |

Use the same [JSON body](../contracts/http.json) for one to 80 distinct
IDs. Requests are read-only. Invalid batches return 400, an unknown city
or product returns 404, and a known product with zero units returns 200.
An incomplete stock record or unavailable database returns 503. The
service never fills gaps with zero or returns a partial batch.

Port 9090 separates process health (`/healthz`) from database readiness
(`/readyz`). Readiness checks authenticated access and migration version 2.
It does not audit every stock row. The Compose service limits DNS retries
when the database disappears. The [metrics endpoint](metrics.md) reports
traffic, calls to `inventory-db` and process resources. Database checks
from `/readyz` are excluded from the dependency counts.
