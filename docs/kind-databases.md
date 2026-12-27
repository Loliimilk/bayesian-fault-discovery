# Five PostgreSQL instances in Kind

Use this stage on an idle, single-node [Kind lab](kind.md) before deploying
the [store services](kind-store.md). Each owner in the [target registry](../contracts/targets.json)
has one StatefulSet, one headless Service and its own retained volume claim.
A database pod replacement is an explicit acceptance check. No command
here deletes a claim, resets data or upgrades an existing schema.

| DNS in `bfd-store` | PostgreSQL database | Application role | Claim |
|---|---|---|---|
| `catalog-db` | `catalog` | `catalog_app` | `data-catalog-db-0` |
| `inventory-db` | `inventory` | `inventory_app` | `data-inventory-db-0` |
| `pricing-db` | `pricing` | `pricing_app` | `data-pricing-db-0` |
| `order-db` | `order` | `order_app` | `data-order-db-0` |
| `payment-db` | `payment` | `payment_app` | `data-payment-db-0` |

## Inspect offline

```sh
python3 -B tools/kind_databases.py plan
python3 -B tests/test_kind_databases.py
```

The JSON preview contains a shared initialization ConfigMap, five Services,
five StatefulSets with claim templates, five migration Jobs and five check
Jobs. It uses placeholder labels and a placeholder image. Secrets are
omitted. Use the installer to create resources.

## Install on a verified lab

Complete the node and repeatability checks first. Use a clean committed
checkout, a working Docker build environment and the intended local Docker
context. Run from the repository root in Linux. Replace `default` only
with the verified active context. Allow room for images and five 1 GiB
ReadWriteOnce claims in the `standard` storage class. The local provisioner
shares the node filesystem. Claim sizes do not reserve five separate disks.

```sh
python3 -B tools/kind_databases.py install --context default
```

Live commands use the same lock, private kubeconfig, engine and namespace
UID checks as bootstrap. They build the `kind-db` target from the
[store Dockerfile](../apps/store/Dockerfile.service), tag it with the Git
commit, then load it into `bfd-lab`. Jobs only use this local image. The
database runs the digest-pinned PostgreSQL 16 image from Compose.

Installation requires an empty namespace except for the root CA ConfigMap.
It creates two independent immutable Secrets per database via standard
input. The PostgreSQL pod mounts both files. The migration Job mounts its
own administrator password. The check Job mounts its own application
password. Future services should mount key `password` from the corresponding
`<owner>-db-app` Secret at `/run/secrets/<owner>_app`. Keep cluster
administrator access private. Anyone able to read Secrets or create
arbitrary pods in the namespace may be able to access the credentials.

The [bootstrap SQL](../infra/postgres/001-owner.sh) initializes roles and
migration 1 on an empty data directory. Each migration Job applies schema
version 2 with the same verified fixtures as Compose. Wait for the command
to finish. A partial failure leaves resources for diagnosis. Inspect the
failed Job promptly. Finished Jobs expire after five minutes. Do not
regenerate credentials or remove volumes to retry a partial install.

## Verify the initial state

Installation runs verification automatically. To repeat it before any
application writes, run the following command.

```sh
python3 -B tools/kind_databases.py verify --context default
```

- Check one Ready pod and one matching EndpointSlice address and target
  UID per Service, five distinct bound volumes, and internal TCP port 5432
  without host networking or host ports.
- Run one application login against all five DNS names per Job. Require
  five accepted connections and twenty explicit authentication failures
  across the matrix. DNS failures and timeouts fail verification.
- Check PostgreSQL 16, restricted roles, table ownership, both migration
  IDs and every initial row, including derived Inventory product IDs.
  Order and Payment must be empty. This command checks a clean baseline
  and will reject a store with completed orders.

## Replace one pod

Only use this on an idle lab. The selected database will be briefly
unavailable. The following example targets Inventory.

```sh
python3 -B tools/kind_databases.py replace --context default \
  --owner inventory --confirm evict-one-pod
```

The command verifies all five databases, checks the bindings again, then
requests one [eviction](https://kubernetes.io/docs/concepts/scheduling-eviction/api-eviction/)
with a pod UID precondition. It waits for a new Ready pod and repeats
the entire matrix and data comparison. Only the selected pod UID may
change. The claims, volume names, Services, StatefulSets, migration IDs
and remaining four pod UIDs must match. Save the initial and final JSON
lines and check the exit code. The initial line alone cannot confirm
persistence.

The [StatefulSet](https://kubernetes.io/docs/concepts/workloads/controllers/statefulset/)
retains claims on scale-down and deletion. Destroying the Kind node can
still destroy all five databases. This test covers a pod replacement on
one node. It establishes neither node failure tolerance nor backup recovery.
