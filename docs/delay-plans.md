# Preview a store delay

The [planner](../tools/plan_delay.py) translates a [delay command](delay-space.md)
into zero, one or two proposed NetworkChaos resources. It has no apply
command. The existing [load runner](load.md) still accepts controls only.

## Check the mapping offline

From the repository root, run the [planner tests](../tests/test_plan_delay.py)
with Python 3.10 or later. No Docker engine, cluster or credentials are needed.

```sh
python3 -B -m unittest discover -s tests -p test_plan_delay.py -v
```

The test uses synthetic pod identities. It checks all 55 single delays,
1,375 pairs and the zero control. Each positive coordinate produces one
resource. The complete grid produces 2,805 resource descriptions.
A zero coordinate never expands into a selector.

For example, the vector `[0,0,0,0,0,150,0,0,0,0,400]` affects two pods
even though both belong to the same owner.

| Target | Owner | Component | Pod name in the fixture | Latency |
|---|---|---|---|---|
| payment | payment | http | payment-rs-pod | 0.15s |
| payment-db | payment | database | payment-db-0 | 0.4s |

The full eleven-coordinate vector stays in milliseconds. The planner
uses the controller export once to format the latency in seconds.
Each resource requests a delay in direction `to` with zero jitter,
correlation `100` and a fixed duration of `100s`. This duration limits the
requested intervention. The [observation window](design.md#workload)
still depends on observing simultaneous exposure. A duration field alone
cannot prove that a fault took effect or that cleanup succeeded.

## Inspect an admitted run

This optional command reads the dedicated Kind lab. It requires an
existing [verified release](chaos-mesh.md), an idle lab, a clean checkout
and a passing [readiness record](trial-evidence.md) for the same revision.
Use the retained digest **after** readiness. An operator must already have
authorized the lab and enabled `chaos-mesh.org/inject=enabled` on
`bfd-store` alone. The flag confirms the intended namespace for this
preview. It cannot change namespace annotations.

```sh
python3 -B tools/plan_delay.py "$RUN_ID" --context default \
  --expect "$READINESS_SHA256" --opt-in bfd-store
```

The command acquires the existing exclusive lab lock. It verifies the
store namespace UID, workload owners, endpoints, images and pod identities.
For each active target it requires exactly one match on all five labels
in `bfd-store` before adding the pod name. It counts even terminating
matches. The pod must be running and ready on the lab node and must
use its own network namespace.

Each [selector](https://chaos-mesh.org/docs/next/define-chaos-experiment-scope/)
includes the namespace, lab UID, application, component, owner, workload
name and `metadata.name` field. Mode `one` limits the selection. The
resource metadata records the run ID, target, fault type, lab UID and
expected pod UID. A second store inventory must match, and rebuilding the
plan must reproduce every field. The command rechecks ownership, the
trial digest and namespace opt-in before returning JSON.

## Interpret the result

The output contains `preview_only`, the readiness digest, the plan and
its SHA-256 digest. Diagnostics go to standard error. Treat the result
as a snapshot. The lock ends when the preview finishes and cannot exclude
external Kubernetes clients. A replacement pod can reuse a StatefulSet
pod name. The expected UID annotation records evidence and Chaos Mesh
does not enforce it as a selector.

Do not submit saved output. A future executor must recheck the lab and
target identities under the lock immediately before each operation,
verify joint exposure on the same pods, and confirm cleanup and recovery.
A failed check stops the preview without producing a partial plan.
