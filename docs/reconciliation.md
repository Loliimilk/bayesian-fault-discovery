# Reconciling Order and Payment

A checkout can time out after [Payment](payment.md) commits but before
[Order](order.md) saves the authorization ID. The client saw a timeout.
The server may later establish that the payment succeeded. Keep those
observations separate when scoring an experiment.

## Run after traffic drains

Start with the [checkout stack](order.md) built from this revision.
Stop all traffic sources and wait for outstanding requests to finish.
Run the following commands from the repository root as needed.

```sh
python -B tools/reconcile_orders.py
python -B tools/reconcile_orders.py --apply --key example-01-checkout-42
python -B tools/reconcile_orders.py --apply
```

The first command audits both journals without changing them. The
second tries to recover one key. Replace the example with the key of
an actual test order. The third checks every pending order. Both repair
modes finish with a full audit, including records outside the selected
key. No command starts containers, sends an authorization POST, deletes
records or resets data.

| Exit | Meaning | Action |
|---|---|---|
| 0 | Both journal summaries match and remain stable across two reads. | Continue with the remaining recovery checks. |
| 1 | A command failed, timed out or returned invalid audit data. | Block the next trial and inspect the services. |
| 2 | Evidence is incomplete, inconsistent or changing. | Block the next trial and investigate. |

Only accept exit 0 with `"settled": true`. Missing output or any other
exit must block progress. A journal pass alone cannot establish that
traffic stopped, the fixture was restored or the testbed is healthy.
There is no background worker or experiment scheduler in this step.

## Recovery by key

The [Order recovery command](../apps/store/recovery.py) reads pending
rows from order-db. For each one it sends exactly one
`GET /internal/authorizations` to Payment with the original
`Idempotency-Key`. No database transaction spans that HTTP call.

* A 200 must contain an authorized decision, a valid authorization ID
  and the exact order ID, currency and integer amount from the quote.
  Order saves the decision only if the key, ID, quote and pending state
  still match. A competing update cannot be overwritten.
* A 404 means the decision was not visible at lookup time. Leave the
  order pending. A later invocation can observe a late commit. Never
  replay payment or assume a decline from elapsed time.
* A timeout, malformed reply, mismatch or failed update leaves the gate
  blocked. A new audit is required even if another writer has finished.
* Checking rows lack a committed quote. They require investigation and
  always block the gate. Completed failures require no payment. A
  confirmed order must have a matching authorization.

Each successful update commits independently. If the command is
interrupted, rerun it after traffic drains. Already confirmed rows are
skipped. A subsequent checkout with the same key can return the stored
201. That status belongs to the replay. Never replace an earlier 504
or client timeout with it in a measurement file.

## Independent journal checks

The [Compose command](../tools/reconcile_orders.py) runs the
[local audit](../apps/store/journal_audit.py) inside each owner with
that service's existing login. No cross-database queries, new network
routes or shared database credentials are required.

Order checks its confirmed responses against stored quotes. Payment
checks its decision fingerprints. Each owner sorts and hashes tuples
of key, order ID, currency, amount in cents and authorization ID.
Only counts and a SHA-256 digest leave each audit. Comparing both
digests catches missing, unmatched and mispaired decisions even when
the counts are equal.

For example, after recovering one lost reply in an otherwise empty
stack, expect one confirmed order, one authorization, matching digests,
zero checking and pending orders, and `"recovery": {"recovered": 1}`.
A second full repair should report `"recovery": {}`.

Two equal observations help detect changes during the audit. They
are not an atomic snapshot across databases. The caller must prevent
new writes and retain the original client events. The audit covers the
entire isolated stack and is not scoped to a run ID.
[Trial maintenance](trial-state.md) uses the same summary functions under
table locks and requires each stored key to belong to the current trial.

## Reproduce the checks

```sh
python -B tests/test_reconciliation.py -v
python -B tools/check_reconciliation.py
```

The first command uses loopback HTTP and simulated records. The
[disposable Docker check](../tools/check_reconciliation.py) starts
the four checkout services and their databases. It withholds a real
Payment reply past Order's timeout, checks the original 504, recovers
the key and verifies the replay. A separate fixture commits a decision
only after a 404. The check repeats recovery and then deliberately adds
an unmatched authorization. The final gate must block. All test-only
writes and cleanup stay inside the disposable project.
