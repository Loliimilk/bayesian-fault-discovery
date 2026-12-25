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

## Project status

The [service contracts](contracts/README.md) define the target order,
database ownership and HTTP exchanges. The [fixture generator](apps/store/README.md)
builds the initial records for all five owners offline. The
[PostgreSQL setup](docs/databases.md) starts five separate instances and
checks access and persistence in Docker. The HTTP services, experiments
and optimizer are still to come.

## Getting started

From the repository root, check the environment, verify the store snapshot
and test the contracts without starting Docker.

```sh
python -B tools/check_env.py
python -B apps/store/fixtures.py
python -B tests/test_contracts.py -v
python -B tests/test_fixtures.py -v
python -B tests/test_database_setup.py -v
```

With Docker running, use `python -B tools/check_databases.py` for the
[disposable integration test](docs/databases.md).

See the [development guide](docs/setup.md) for the optional container
check and local test commands. Before contributing, review the
[publication checks](SECURITY.md) and enable them in your clone.
