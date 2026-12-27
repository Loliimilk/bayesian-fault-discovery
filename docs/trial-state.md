# Restoring a trial between runs

Use a fresh, single-writer Compose project for trial data. The
[trial harness](../tools/trial_state.py) allocates its own project,
five volumes, credentials, working directory and loopback port. It has
no command for attaching to a persistent store. Leave other stacks alone.

## Reproduce the check

Use the [local Docker setup](stack.md) with Compose support for
`start --wait`. Run from the repository root.

```sh
python -B tests/test_trial_state.py -v
python -B tools/check_trial_state.py
```

The first command exercises the guards without Docker. The second runs
a real checkout, restarts Order and checks that replay returns the same
receipt. It tests a foreign product ID and an unfinished order inside
transactions that roll back. Then it removes one stock row, runs two
refills, changes one quantity and restores the baseline twice with a
service start and drain in between. The two stock edits simulate drift.
Checkout itself reads availability without decrementing stock.

| Operation | Effect on data | Allows reuse |
|---|---|---|
| Restart | Retains the five volumes and journals | No |
| Migration | Installs a new schema version once | No |
| Refill | Inserts missing reference rows only, preserving both journals | No |
| Restore | Restores missing rows and known stock quantities, removes reconciled trial records by exact key | After verification |
| Dispose | Removes the verified temporary project, including its volumes | Ends the session |

For this check expect one insertion followed by zero, one restored
quantity, one cleared order and one cleared authorization. The second
restore must change zero rows and preserve all five database identities.

## Maintenance protocol

1. Enter `isolated_trial()`. Verify an empty initial state against the
   [pinned fixture](../apps/store/seed/manifest.json) and record container
   IDs and both migration UUIDs per owner. The driver must exclusively
   control traffic, Docker and the working directory for the session.
2. Allocate each checkout key with `trial.issue_key()` before sending the
   fixture request. Keep the key for replays. The client must retain its
   own observations, including timeouts. Some issued keys may never reach
   Order. Every stored key must have been issued during this trial.
3. Stop the client, join its workers and call `trial.drain()`. Gateway
   stops accepting calls first, followed by Catalog and Order, then
   Inventory, Pricing and Payment. Each server joins accepted API handlers
   on SIGTERM. A forced stop, unexpected exit, replaced container or
   unhealthy database blocks maintenance.
4. Call `trial.maintain("refill")` for missing rows if needed. Call
   `trial.maintain("restore")` before starting another trial or leaving
   the context. Maintenance acquires locks on all owner tables before
   checking the data. A local PostgreSQL session in each container uses
   the matching owner role. Application accounts gain no write privileges.
5. The [validator](../tools/trial_store.py) checks the stored request
   and its fingerprint. It compares [journal summaries](reconciliation.md)
   by key, order, currency, amount and authorization. A recorded failure
   before authorization can be cleared. A pending or checking order,
   mismatched payment, extra reference key, changed description or price,
   unexpected owner or incomplete export blocks writes. The restore
   procedure does not attempt payment recovery.
6. Verify all five snapshots in fixture order, including all 1,280 stock
   quantities and the separate derived product ID set. Check the data
   again on fresh connections after commit. Call `trial.start()` to reuse
   the same volumes. Leaving the context after a verified restore
   rechecks the state and disposes of the project.

## Evidence and failure handling

Check the printed directory under `runs/`. The example saves the original
receipt, replay and pre-edit snapshot. Each maintenance operation writes
a new `before.json` with the locked rows, audit, issued keys and instance
identities. It flushes and reads back the export before changing rows.
`complete.json` records the export SHA-256, changed row counts and verified
hashes. Only restore verifies all five hashes. Keep these records private.

[Owner transactions](../tools/trial_sql.py) commit sequentially. There is
no distributed atomic commit. An interruption can leave a partial restore.
A missing completion record or a blocked session disqualifies reuse. A
failure during the trial keeps its workspace and project for inspection.
Stop traffic, preserve the evidence and inspect each owner before deciding
what to do with that project. Its workspace includes local credentials.
Do not publish it or run a blanket volume cleanup.

This check covers application rows and local process shutdown. It does
not reset PostgreSQL caches, disk layout or runtime statistics. Readiness
under load and the experimental cooldown still require separate checks.
