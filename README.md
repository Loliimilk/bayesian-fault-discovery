# Bayesian Fault Discovery

Can Bayesian optimization find a service-level objective (SLO) breach
in fewer trials than random search or a fixed grid traversal?

Circuit Harbor, a fictional US electronics store, provides two ways to
study that question. A delay in Pricing can affect both browsing and
checkout. A delay in Payment lies on the checkout path alone. The goal
is to discover which interventions actually cause a breach under load.

## Planned testbed

![API Gateway routes requests to Catalog and Order. Both call Inventory and Pricing. Only Order calls Payment. Each backend owns a separate database.](docs/architecture.svg)

The six application services and five PostgreSQL instances give the search
**11 targets**. Testing one or two targets at five nonzero delay levels
yields **1,430 scenarios**. Each search method gets the same trial budget.

The plan uses a local Kubernetes cluster, k6 for client traffic, Chaos Mesh
for network delays, and Prometheus for diagnostics. The
[experiment design](docs/design.md) explains how to score each operation,
compare search methods and check recovery.

## Try the search offline

[Replay six synthetic decisions](docs/search-replay.md) with Python and
the locked numerical packages. The example shows how an observed breach
changes the next choice, from seeking a first breach to finding one at
lower cost. It needs no Docker engine, cluster or credentials.

## Project status

The [service contracts](contracts/README.md) define the target order,
database ownership and HTTP exchanges. The [fixture generator](apps/store/README.md)
builds the initial records for all five owners offline. The
[PostgreSQL setup](docs/databases.md) starts five separate instances and
checks access and persistence in Docker.

[Catalog](docs/catalog.md) assembles 80 product listings per city.
It gets availability from [Inventory](docs/inventory.md) and USD prices
from [Pricing](docs/pricing.md). Inventory also serves city and store
information. Pricing calculates pre-tax order totals with delivery.
[Payment](docs/payment.md) records simulated authorizations and returns
the stored decision when a caller repeats a completed request.
[Order](docs/order.md) coordinates checkout across Inventory, Pricing
and Payment without a prior browse request. [Reconciliation](docs/reconciliation.md)
can recover a lost payment reply and detect unmatched authorizations.
[API Gateway](docs/gateway.md) exposes the four public API routes on
IPv4 loopback. The complete service graph runs locally in Compose.
The [Circuit Harbor storefront](docs/storefront.md) uses the same Gateway
for city selection, browsing and simulated checkout. An interrupted
order keeps its original request key across reloads.
[Trial maintenance](docs/trial-state.md) restores a verified dataset
between runs in a dedicated Compose project. Experiment scheduling
and the optimizer are still to come.

The [Kubernetes prerequisites](docs/platform.md) cover pinned Linux
clients, host resources, Docker and an existing single-node cluster.
The [Kind bootstrap](docs/kind.md) provisions a single control plane
and a private kubeconfig. The [Kind database installer](docs/kind-databases.md)
targets the empty `bfd-store` namespace. It checks all five database
roles and can replace one pod to verify persistence. The
[Kind store installer](docs/kind-store.md) adds six HTTP services and
records all 11 targets. Its checkout check uses a temporary Gateway port.
All six services expose [request, dependency and process metrics](docs/metrics.md)
on their management listeners. The [Prometheus collector](docs/telemetry.md)
checks one minute of service scrapes, SQL readiness and resource samples
for all 11 store pods in Kind. Run the [readiness check](docs/readiness.md)
on an idle, initialized lab before starting a trial. It verifies the
baseline without placing a test order. The [trial recorder](docs/trial-evidence.md)
freezes the planned inputs and records a separate, one-time readiness
decision. Preparing a record produces no traffic or fault measurements.
The [k6 control](docs/load.md) schedules independent browse and checkout
requests. Submission requires explicit confirmation and writes test orders.
The [client scorer](docs/client-scoring.md) evaluates each operation
separately and reports the larger deviation when both scores are available.
Its worked example runs offline with classified outcomes.
The [capture reader](docs/client-capture.md) checks both k6 streams
against one observation window before computing those scores.
The [control archive](docs/control-evidence.md) binds these observations
to the generator, target pods, resource samples and Order and Payment
journals. Replay checks the files and recomputes both client scores.
The [dependency graph](docs/dependency-graph.md) can then be frozen
offline if the configured endpoints and observed calls match the
contract for both browse and checkout.
[Target ranking](docs/target-ranking.md) computes directed betweenness
from the reference or a verified control. The optional four-target filter
keeps 87.5% of the centrality score. The main comparison keeps all eleven targets.
The [delay space](docs/delay-space.md) contains 1,430 unique nonzero
commands, or 170 with the reference filter. Both use the same eleven
positions and a separate zero-delay control.
The [intervention cost](docs/delay-space.md#check-intervention-cost) uses
all eleven positions in either case. The same threshold covers 880 full
commands and 110 of the 170 in the filtered set.
The [optional Chaos Mesh installer](docs/chaos-mesh.md) checks the 2.8.10
Helm chart and the dedicated Kind context before installation. It leaves
namespace opt-in and fault injection to separately authorized work.
The [delay planner](docs/delay-plans.md) checks each active target against
the store inventory and previews up to two NetworkChaos resources.
It never submits them.
The [delay session](docs/delay-session.md) checks joint exposure and
conditional cleanup. Its tests use a simulated cluster and clock.
The [recovery guard](docs/cooldown.md) reconciles captured checkouts,
verifies the restored fixture and requires 13 consecutive healthy
observations plus a final check before the next start.
The [single-trial coordinator](docs/guarded-trial.md) connects both k6
streams to a control or one or two concurrent delays. It records the
first observed request, checks cleanup and replays the client score.
The integration tests use synthetic captures and a simulated cluster.
The [Gaussian process](docs/gaussian-process.md) estimates the probability
that either route will breach its SLO in the next usable trial. Its tests
cross-check all 1,430 commands against an independent numerical calculation.
The initial length scales and noise variance still need calibration.
[Candidate ranking](docs/acquisition.md) uses these forecasts to seek a
first breach, then a lower-cost breach. When no cheaper command remains,
it prioritizes uncertainty about the underlying response.
The [search loop](docs/search.md) updates the model after usable trials,
tracks spent attempts and compares each model choice with two references
from the first fit. The example runs offline.
The [random search baseline](docs/search.md#random-search-without-replacement)
draws from the same 1,430 commands without replacement. You can inspect
the entire planned sequence before collecting any outcomes.
The [grid baseline](docs/grid-search.md) visits the same commands in a
fixed order. Its offline plan shows how often each target, delay and
cost occurs when the budget covers only part of the grid.
The [campaign coordinator](docs/search-campaign.md) journals decisions
and outcomes under one lab lock. Both load controls must pass before
a search can be included in a comparison.
The [optimizer image and Kind launcher](docs/optimizer-job.md) separate
offline replay from live measurements. Preview either mode without a
cluster. Each live decision uses a short-lived, unprivileged Job.
The [comparison scheduler](docs/comparisons.md) prepares three separate
studies. Compare the search methods, measure the effect of filtering
targets, or compare repeated updates against one fixed ranking.
Inspect the planned order, seeds and load budget before starting a lab.

## Run the store

With a Linux amd64 Docker engine and a recent Compose plugin, run these
commands from the repository root.

```sh
python -B tools/local_env.py
docker compose -f compose.stack.yaml up --build --wait --wait-timeout 240 gateway
python -B tools/check_stack.py
```

Open `http://127.0.0.1:8787`. The [local stack guide](docs/stack.md)
lists connections, startup conditions, file checks and how to stop the stack.

## Getting started

From the repository root, check the environment, verify the store snapshot
and test the contracts without starting Docker.

```sh
python -B tools/check_env.py
python -B apps/store/fixtures.py
python -B tests/test_contracts.py -v
python -B tests/test_fixtures.py -v
python -B tests/test_database_setup.py -v
python -B tests/test_inventory.py -v
python -B tests/test_pricing.py -v
python -B tests/test_catalog.py -v
python -B tests/test_payment.py -v
python -B tests/test_order.py -v
python -B tests/test_reconciliation.py -v
python -B tests/test_gateway.py -v
python -B tests/test_stack.py -v
python -B tests/test_trial_state.py -v
python -B tests/test_compose.py -v
python -B tests/test_footprint.py -v
python -B tests/test_toolchain.py -v
python -B tests/test_platform.py -v
python -B tests/test_readiness.py -v
python -B tests/test_record_run.py -v
python -B tests/test_kind_load.py -v
python -B tests/test_load_evidence.py -v
python -B tests/test_topology_sources.py -v
python -B tools/rank_targets.py reference
python -B tests/test_centrality.py -v
python -B tools/inspect_space.py
python -B tests/test_fault_space.py -v
python -B tests/test_intervention_cost.py -v
python -B tools/kind_chaos.py plan
python -B tests/test_kind_chaos.py -v
python -B tests/test_bootstrap_kind.py -v
python -B tests/test_kind_databases.py -v
python -B tests/test_kind_store.py -v
python -B tests/test_store_metrics.py -v
python -B tests/test_telemetry.py -v
```

Run the [capture and scoring tests](docs/client-capture.md#offline-tests)
separately with the optimizer source directory on the Python path.

Run `node --test tests/checkout.test.mjs` with Node.js 22 or later to
check browser checkout logic without Docker or external packages.

With Docker running, use the [full Compose check](docs/compose-check.md)
for both customer paths and database access, or choose a focused test.

```sh
python -B tools/check_compose.py
```

| Command | What it checks |
|---|---|
| `python -B tools/check_databases.py` | Access and persistence across all five databases |
| `python -B tools/check_inventory.py` | Inventory API against SQL, missing data, database outage and recovery |
| `python -B tools/check_pricing.py` | Price pairs, cart totals, delivery threshold, database outage and recovery |
| `python -B tools/check_catalog.py` | Listings in eight cities, dependency outages and recovery |
| `python -B tools/check_payment.py` | Concurrent authorizations, replay, conflicts and persistence across restarts |
| `python -B tools/check_order.py` | Checkout, duplicate requests, lost payment replies and dependency recovery |
| `python -B tools/check_reconciliation.py` | Lost replies, late commits, idempotent recovery and unmatched authorizations |
| `python -B tools/check_gateway.py` | Storefront files, public API, private routes, checkout replay and recovery after a Pricing outage |
| `python -B tools/check_trial_state.py` | Drain, export, refill, restore and verify the same five databases twice |

To measure the local store, see the [resource check](docs/footprint.md).
It records host and engine headroom separately from the 11 store targets.
The first recorded check stopped on low host memory after teardown.

See the [development guide](docs/setup.md) for the optional container
check and local test commands. Before contributing, review the
[publication checks](SECURITY.md) and enable them in your clone.
