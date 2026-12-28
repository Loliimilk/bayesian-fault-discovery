# Verify a delay session

The [Kind adapter](../tools/kind_delay.py) and [session](../tools/delay_session.py)
implement one nonzero intervention. The [coordinator](guarded-trial.md)
calls `prepare` under its existing lab lock. The `admitted` wrapper
acquires a lock for a standalone session and must never be nested.
The adapter can change the cluster. There is no standalone launch command.
The [control runner](load.md) still rejects nonzero commands.

Run the [offline tests](../tests/test_delay_session.py) from the repository root.
They use synthetic responses and a controlled clock, including for timeouts.

```sh
python3 -B -m unittest discover -s tests -p test_delay_session.py -v
```

## Observe both targets together

Admission checks the frozen trial, passing readiness digest, checkout,
lab ownership, idle Chaos Mesh release and both [opt-ins](delay-plans.md).
It reconstructs the approved plan and compares its digest. Each create
requires fresh pod identities and the same controller and daemon. A lost
create reply leaves ownership unknown. Never retry that create.

One unpaginated NetworkChaos list must contain exactly the expected
resources. A pair that alternates between two single successes never
qualifies. Each [status check](../tools/network_state.py) requires:

- The original resource UID, generation, request spec, run labels and
  expected pod UID. All eleven store pod and container identities must hold.
- Selected and AllInjected true, Paused and AllRecovered false, desired
  phase Run and one Injected record for the expected namespace and pod.
  The counters must show one injection and zero recoveries.
- One corresponding netem rule on that pod, with the right source and
  delay. The instance generation, rule generation and acknowledged
  generation must agree. Any unrelated active rule blocks confirmation.

| Timing constraint | Value |
|---|---:|
| Start budget from session entry through first joint confirmation | 20 s |
| Requested resource duration | 100 s |
| Poll period while waiting / after confirmation | 1 s / 5 s |
| Maximum read interval / maximum observation gap | 4 s / 9 s |
| Maximum node clock bound | 5 s |
| Coverage from first joint confirmation | 50 s |
| Cleanup retry budget | 30 s |

The start and cleanup budgets govern polling. In-flight requests can
finish after a deadline. The local TTL check starts before the first
create. It does not predict the exact time of controller recovery.

The first joint sample ends at time `e` with clock bound `b`. Use
`a = e + b` as the conservative anchor. Require consecutive confirmations
until a sample starts at `s` with `s - b >= a + 50 s`, using that sample's
bound. This covers [client starts](client-capture.md) in
`[a + 5 s, a + 45 s)` and the last request deadline. Loss of joint
status, a changed identity or a timing violation invalidates the span.
Pod, network and per-pod lists are separate reads. Polling cannot detect
every change between samples or measure actual packet delay.

## Verify removal

The session records intent before each create and takes ownership only
from its response. Cleanup runs on success, exceptions and interruption.
Only a matching UID, name, namespace and ownership metadata qualify.
Every delete includes server-side [UID and resource version preconditions](https://kubernetes.io/docs/reference/kubernetes-api/definitions/delete-options-v1-meta/).
On conflict, read again. Never adopt another object by name or remove
a finalizer. A successful DELETE response alone cannot confirm removal.

The [Chaos Mesh traffic controller](https://github.com/chaos-mesh/chaos-mesh/blob/v2.8.10/controllers/chaosimpl/networkchaos/trafficcontrol/impl.go)
can [clear rules](https://github.com/chaos-mesh/chaos-mesh/blob/v2.8.10/controllers/chaosimpl/networkchaos/podnetworkchaosmanager/transaction.go)
while the pod still owns a PodNetworkChaos object. Require no remaining
NetworkChaos objects. For each observed traffic rule, require the same
per-pod object with a newer, fully acknowledged empty generation. During
idle checks, accept only empty state belonging to a current store pod
with no reported failure. Never delete the controller's per-pod state.

## Controller loss and operator recovery

Numbered files under `runs/delays/<run_id>/` preserve the plan, create
receipts, observations, timing, foreign identities, cleanup requests and
the observed removal. A missing `complete.json` blocks the next delay
session in this checkout, including after an aborted trial. A seal means
the session completed and rule removal was observed. It does not certify
store recovery or authorize another trial.

If the coordinator dies, the controller becomes unavailable, or a request
outcome is unknown:

1. Stop the series. Preserve the journal and capture the current lab identity,
   controller and daemon health, NetworkChaos and PodNetworkChaos lists.
   Keep the store isolated. Do not start a second coordinator.
2. Compare the namespace UID, run labels, resource UIDs and pod owners
   against the saved receipts. Treat missing receipts and mismatches as
   unresolved. Do not delete unknown resources or retry a create.
3. Restore controller and daemon availability under operator supervision.
   Allow normal reconciliation and TTL recovery. Elapsed time alone
   cannot prove removal. Inspect any pending finalizers and failed rules.
4. For a known residual resource, require independent authorization and
   the same ownership checks and delete preconditions. If ownership or
   recovery remains uncertain, quarantine the lab and preserve the data
   for review. Never force cleanup or fabricate a completion file.
5. Confirm removal, run [release verification](chaos-mesh.md) and
   [store readiness](readiness.md), then reconcile writes and review the
   interrupted run. Preserve the entire blocked directory separately
   before an authorized reset. A new attempt needs a new run ID.
