# PostgreSQL isolation

The [Compose project](../compose.yaml) starts five PostgreSQL 16 instances
on a private project network. Each has a separate volume and a dedicated
login. No database port is published on the host. This stage initializes
database ownership and migration history. Business tables and imports of
the [store fixtures](../apps/store/README.md) belong to the service stages.

## Check a disposable stack

Use the [development setup](setup.md) with a local Linux amd64 Docker
engine and Compose. Run these commands from the repository root.

```sh
python -B tools/check_env.py --containers
python -B tools/check_databases.py
```

The [check](../tools/check_databases.py) uses a temporary directory, fresh
credentials and a randomly named project. It needs no system PostgreSQL
installation. The first run may download images and Python wheels. The
[client image](../apps/store/Dockerfile.db-check) uses Python 3.12 and
installs only binary packages matching the [lock file](../apps/store/requirements.lock).
Both base images are pinned by digest.

The client tries each of the five application logins against each database.
Expect five successful connections and twenty authentication failures.
Timeouts and DNS errors fail the check. For each accepted connection it
checks the database, user, owner, restricted privileges and migration ID.
It then recreates all five containers with the same volumes and repeats the
matrix. The five stored instance IDs and the secret files must stay unchanged.

The test checks Docker configuration, container metadata and database
logs for the generated secret values. It tears down its own project and
volumes in a cleanup block. The client image may remain cached. If the
engine stops during cleanup, use the printed project name to identify
any remaining resources before intervening.

## Keep a local stack

Run the following separately if you want persistent development databases.

```sh
python -B tools/local_env.py
docker compose config --quiet
docker compose up --wait
docker compose ps
```

Use `docker compose down` to stop this stack while retaining its volumes.
The [initial migration](../infra/postgres/001-owner.sh) runs once per empty
volume. It records version 1 and a unique instance ID. A later change to
that script cannot upgrade an existing volume.

The [settings generator](../tools/local_env.py) creates ten independent
secrets in the ignored `secrets/` directory. Run it in a private checkout.
On POSIX the enclosing directory grants access only to its owner. Files
inside allow reads by the container UID through individual bind mounts.
On Windows keep the directory under a private user ACL. Never copy secret
files into an image, a Git commit or an experiment report.

Preserve this directory with the volumes. Repeating the command verifies
the existing files and leaves them untouched. It refuses a partial set.
If the entire directory is lost, restore it from a private backup before
running the generator. Newly generated files cannot change stored passwords.

## Application connection template

| Host | Database | Application login | Compose secret |
|---|---|---|---|
| `catalog-db` | `catalog` | `catalog_app` | `catalog_app` |
| `inventory-db` | `inventory` | `inventory_app` | `inventory_app` |
| `pricing-db` | `pricing` | `pricing_app` | `pricing_app` |
| `order-db` | `order` | `order_app` | `order_app` |
| `payment-db` | `payment` | `payment_app` | `payment_app` |

Use the [connection helper](../apps/store/database.py) from a service
container on the project network. Mount only its own application secret.
For example, Catalog can check authenticated access on port 5432 as follows.

```python
from database import connect

with connect(host="catalog-db", database="catalog", user="catalog_app",
             password_file="/run/secrets/catalog_app") as db:
    db.execute("SELECT 1").fetchone()
```

The database owner is a separate role without login rights. The application
can connect, use the public schema and read migration history. The bootstrap
account is reserved for administration. Gateway receives no database secret.
Only the disposable test client gets all five application secrets.

The isolation check measures login permissions and persistence. The
instances still share the Docker engine, host storage and network.
