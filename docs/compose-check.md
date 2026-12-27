# Checking both customer paths in Compose

Run from the repository root with the [local Docker setup](stack.md).
Only the second command needs Docker.

```sh
python -B tests/test_compose.py -v
python -B tools/check_compose.py
```

The [runner](../tools/check_compose.py) creates a uniquely named,
single-use project. It uses five fresh volumes and a dynamically
allocated Gateway port on IPv4 loopback. No persistent store is needed.
The check makes 16 explicit HTTP requests, without automatic retries.

## Expected observations

The first request places an order without browsing. Repeating the same
body and key must return the original receipt. Changing the city under
that key must return 409. Every successful listing must match all 80
products in fixture order, with each price taken from Pricing and each stock
quantity summed across the Seattle stores. The example order costs $699.99
before tax with free shipping.

| Dependency state | Seattle listing | New checkout | Replay of original receipt |
|---|---|---|---|
| All services available | 200 | 201 | 201 |
| Pricing stopped | 503 | 503, recorded failure | 201 |
| Pricing restarted | 200 | 201 | Already checked |
| Payment stopped | 200 | 503, unresolved | 201 |
| Payment restarted | 200 | 201 | Already checked |

The runner stops only one dependency at a time and requests its restart
even if an assertion fails. It verifies the original container identities
and health after each restart. A new checkout gets a fresh key. Replaying
the key used during the Pricing outage must return the same stored 503.
Replaying the key used during the Payment outage must return 409 with
`in_progress`. No second authorization is requested for this key.

## Database boundaries

Before and after the HTTP sequence, the [role probe](../apps/store/db_probe.py)
runs inside each of the five backends with only its own application
credential. It checks the configured database, role privileges, migration
versions and instance identity. Expect five allowed connections and 20
authentication rejections per pass. DNS errors and connection timeouts
fail the check. These tests cover login isolation on a shared backend
network. They do not measure network policy enforcement.

## Evidence and teardown

Each invocation prints a new directory under `runs/`. Keep it private.
Numbered files contain the HTTP requests, statuses, headers and response
bodies. The runner also records both access matrices, the two reconciliation
reports, timestamped Compose logs and a final snapshot of all five stores.

The final audit must find three confirmed orders matched to three
authorizations, one failed order and one pending order. An unavailable
Payment service can leave Order without a visible decision. Even when
fresh requests succeed, the [reconciliation gate](reconciliation.md)
must block reuse. This deliberately unresolved case runs last.

This is a disposable negative test. It never resets an unresolved journal
for another trial. It verifies the exact expected keys and exports the
snapshot before disposing of the project. Only successful teardown writes
`complete.json` with `eligible_for_reuse` set to `false`. If the check
fails, inspect the printed workspace before removing anything. It can
contain local credentials. The [reusable trial protocol](trial-state.md)
still requires complete reconciliation before restore.

Stopping Compose services exercises application behavior. It does not
simulate network delay, estimate an SLO or establish a failure rate.
