# Recovery between trials

The recovery guard answers one question. Is the isolated store ready
for the next trial? It does not change the previous client score or
establish that the store meets its objectives under load.

## Scope and evidence

[The Kind adapter](../tools/kind_cooldown.py) is an internal interface
for a coordinator holding the exclusive lab lock. There is no recovery
CLI. The existing k6 command still accepts controls only. The
[single-trial coordinator](guarded-trial.md) calls the guard under the
same lock as the load and delay sessions.

The caller must stop the generator, finish network cleanup, verify the
load archive and retain its digest and the admission digest independently.
It must explicitly authorize `restore-issued-checkouts` on this disposable
store. An unrelated writer, a shared database or independent use of the
store invalidates the procedure.

1. Match the frozen revision, readiness receipt, namespace, node, pods,
   volume bindings and successful generator exit. For a delay, require the
   [cleanup record](delay-session.md). Recheck the archive digest and the
   hashes of the initial state, context and event stream. Pair checkout
   starts with terminals by run, capture and iteration. A timeout can own a
   late order. An HTTP 201 requires a corresponding confirmed order.
2. Check for active Jobs, competing k6 pods and outstanding chaos resources.
   Read `/readyz` and `/activity` on management port 9090 of the six APIs.
   Two samples at least five seconds apart must show zero in-flight API
   handlers and unchanged cumulative accepted connection counts. Each
   drain has a separate 180-second limit. Management calls bypass the
   business listener and never submit a checkout or payment.
3. [Export the five datasets](../tools/recover_store.py) and migration
   identities before changes. Verify the pinned reference data, issued
   keys, checkout bodies, amounts, currency and payment matches. First
   validate a projected settlement. A pending order can only consume a
   matching authorization already recorded by Payment. Order looks up
   that decision once and conditionally confirms the order. The second
   drain must account for exactly those Payment connections.
4. Compare two owner audits and the locked SQL snapshot with the projected
   state. Save the reconciled export before removing the exact captured
   journal keys. Verify all five fixture hashes inside the transactions
   and again in new sessions after commit. Unknown keys, changed stock,
   missing decisions and unverified evidence block continuation.

The Kind path uses PostgreSQL
[SHARE ROW EXCLUSIVE](https://www.postgresql.org/docs/16/explicit-locking.html)
locks to exclude writers while allowing ordinary reads. Compose keeps its
existing exclusive mode. Separate databases commit independently. If a
commit is ambiguous, stop and inspect the exports and live journals.
Never infer rollback of the other database or retry deletion automatically.

## One-use admission

The [guard](../tools/cooldown.py) starts its monotonic 180-second
readiness window after fixture restoration and monitor connection.
Each observation examines the following conditions.

- All 11 targets, the node, storage and Prometheus retain their identities.
  The normal readiness checks cover pod stability and resource headroom.
  Controller identities and pressure counters must be stable across the streak.
- No new accepted API connections, busy handlers, competing jobs or
  outstanding injections are visible.
- All 57 required series pass the raw 60-second telemetry audit. The
  latest timestamp of each series must be at most 10 seconds old,
  including the time spent fetching and auditing the monitoring window.

Require 13 consecutive successes spanning at least 60 seconds. Wait
at least five seconds after each completed observation before starting
the next one. A failed observation or changed fingerprint resets the
streak. A final full check must finish and be recorded within 20 seconds
of the last successful observation. Only then can the immediate start
callback run once. Its caller owns tracking of the actual job start.

Evidence goes to `runs/cooldown/<run-id>/` as write-once JSON files.
Keep the full exports private. A missing stage or failed write blocks
admission. Preserve partial records for investigation. The same run
directory cannot be reused.

## Offline verification

Run from the repository root.

```sh
python3 -B -m unittest discover -s tests -p test_cooldown.py -v
```

These tests use simulated time, Kubernetes responses and SQL snapshots.
They cannot establish real polling latency, actual locking behavior or
absence of traffic between samples. Deadlines limit admission. A slow
external command may return after its deadline and cannot grant a permit.
Measure those costs on the target machine and retain separate load-based
controls before drawing conclusions about recovery.
