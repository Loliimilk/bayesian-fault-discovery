# Deploy the store in Kind

Start with a [verified lab](kind.md) and [five initialized databases](kind-databases.md)
in `bfd-store`. Run from a clean Git checkout in Linux, using the same account
and Docker context as bootstrap. The examples use `default`. This stage is for
a dedicated idle lab. It runs no load or fault injection.

## Connections

Each HTTP role has a single-replica Deployment and a ClusterIP Service
on port 8080. Callers use DNS names within the namespace. The kubelet
checks `/healthz` and `/readyz` directly on pod port 9090.

| Role | HTTP destinations | PostgreSQL host | Mounted Secret |
|---|---|---|---|
| Gateway | catalog, order | None | None |
| Catalog | inventory, pricing | catalog-db | catalog-db-app |
| Inventory | None | inventory-db | inventory-db-app |
| Pricing | None | pricing-db | pricing-db-app |
| Order | inventory, pricing, payment | order-db | order-db-app |
| Payment | None | payment-db | payment-db-app |

The installer reuses the [Compose dependency map](../tools/check_stack.py)
and [target registry](../contracts/targets.json). The application constructs
URLs from the configured host names and port 8080. Each backend receives
only its own application password as a read-only file. The pods disable
service-account token mounts, run as non-root, use read-only root filesystems
and drop all Linux capabilities. The initial CPU and memory requests per
service are 50m and 64 MiB, with limits of 500m and 256 MiB. These are
provisional scheduling choices. Measure headroom before using this setup
for experiments.

ClusterIP keeps the ports inside the cluster. Other pods may still reach
them. This stage checks configuration, database authorization and public
HTTP routes. It does not enforce network isolation between pods.

## Preview and install

```sh
python3 -B tools/kind_store.py plan
python3 -B tests/test_kind_store.py
```

Both commands work offline. The preview uses placeholder tags and labels.
To install on the verified machine, use the following commands.

```sh
python3 -B tools/kind_store.py install --context default
python3 -B tools/kind_store.py status --context default
```

Installation uses the same lab lock and ownership checks as bootstrap.
It builds the database helper and six Linux amd64 application images from
the [store Dockerfile](../apps/store/Dockerfile.service), tags them with
the full Git revision and loads them into `bfd-lab`. Application containers
use `imagePullPolicy: Never`. Keep this checkout unchanged through acceptance.

The installer verifies initial database contents, checks that the database
bindings stayed stable, creates the six Services before the Deployments
and waits up to five minutes for readiness after creation. Existing
application workloads stop installation. A partial failure leaves resources
in place for inspection. No command here removes or replaces a deployment.

Use `status` to inspect an installed stack without placing an order.
The check requires 11 active targets, matching Service selectors,
controllers and EndpointSlice addresses, one Ready pod per target and
no additional Services or Ingress. Completed database Jobs are allowed.
Status checks routing and identities. It does not check application data.

## Accept a fresh stack

**This creates one simulated order and one authorization.** Complete all
empty-database checks first. Stop other clients. The command needs the
database helper image loaded during installation. It refuses to start
checkout with populated journals.

```sh
python3 -B tools/kind_store.py accept --context default --confirm create-test-order
```

For direct comparison with an existing [Compose check](compose-check.md),
run the following form instead, substituting its completed evidence directory.

```sh
python3 -B tools/kind_store.py accept --context default --confirm create-test-order \
  --compose-evidence runs/compose-EXAMPLE
```

Both forms use the same fixture and response checks as Compose. The optional
comparison reads the initial hashes and healthy requests from a completed
16-request run. The two environments can issue different order IDs.

1. Verify all five initial datasets. Check the packaged files in each
   running service, Gateway's management listener and the 25 login pairs
   from the five backend pods. Expect five owner logins and twenty explicit
   authentication failures.
2. Open a temporary `127.0.0.1` port to Gateway. Require 404 for the tested
   internal and management routes. Check the Seattle listing against all
   80 products, their order, available units and USD prices.
3. Post the pinned order and replay its key. Both responses must be 201
   with the same confirmed receipt for $699.99 including free shipping.
   Close the port even on failure. Require matching Order and Payment
   journal digests and exactly one confirmed order and authorization.
4. Verify that the 11 pod UIDs, container IDs, image IDs and restart counts
   remain stable throughout the check.

## Evidence and recovery

Each live command prints its own ignored `runs/kind-store-*` directory.
`run.json` records the Git revision, namespace UID and action. Compare
`targets.json` with `final-targets.json` for runtime identities. Acceptance
also saves database and role reports, client exchanges and journal summaries.
Only a successful final check writes `success.json`. A response match alone
cannot establish cluster readiness.

If checkout stops after `checkout-intent.json` appears, retain the key and
inspect the journals before taking any recovery action. Never retry with
a fresh key to resolve an uncertain outcome. Successful acceptance leaves
the order in place. Use a fresh baseline for subsequent experiments.
