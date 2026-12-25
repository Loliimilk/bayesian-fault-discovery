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
steps. This first revision defines the scope and repository conventions.
There is no runnable application yet.
