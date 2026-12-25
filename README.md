# Bayesian Fault Discovery

How much network delay can a service tolerate before the product catalog
misses its service-level objective (SLO)?

This project explores whether Bayesian optimization can find such failures
in fewer trials than random search or a fixed grid traversal. Each method
will use the same set of delay scenarios and the same trial budget.

## Planned testbed

Circuit Harbor is a fictional US electronics store. A request for products
in Seattle will follow this path.

```text
GET /api/products?city_id=seattle

Client -> Web -> Catalog -> Inventory
                    |           |
                    v           v
                 +-----------------+
                 |   PostgreSQL    |
                 +-----------------+
```

The testbed will run on a local Kubernetes cluster. k6 will generate traffic,
Chaos Mesh will inject controlled delays, and Prometheus will collect service
metrics. Client-side errors and response times will determine whether a
scenario violates the SLO.

## Project status

This repository reconstructs an existing prototype in small, reproducible
steps. You can check your development environment and run the repository
tests now. The store and search algorithm are not yet available.

## Getting started

From the repository root, check Python and Git without starting Docker.

```sh
python -B tools/check_env.py
```

See the [development guide](docs/setup.md) for the optional container
check and local test commands. Before contributing, review the
[publication checks](SECURITY.md) and enable them in your clone.
