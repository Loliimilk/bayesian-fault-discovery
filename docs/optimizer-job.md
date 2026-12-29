# Isolated optimizer decisions

The optimizer calculates one delay vector at a time. The host owns the
lab lock, admission, review, load, fault removal and recovery. Each Job
must finish before the next readiness check. This keeps the existing
rule against other active Jobs during a measurement.

## Offline use

From the repository root, use Bash and a Linux amd64 Docker engine.
The first command replays the [synthetic example](search-replay.md).
The second reports the seeded grid. Building may need network access.
The calculation runs with no network or host mounts.

```sh
bash apps/optimizer/run-in-container.sh
bash apps/optimizer/run-in-container.sh --client-space --budget 6 --random-seed 42
```

For host comparison and previews, activate the [locked Python environment](gaussian-process.md#run-the-tests).
Use the same checkout on both sides.

```sh
python -B -m fault_discovery --replay-client-bo examples/search.json
bash ops/run-optimizer-kind.sh --preview --client-control --random-seed 42
bash ops/run-optimizer-kind.sh --preview --client-bo --budget 6 --random-seed 42
```

A preview renders the first **calculation** for the selected mode with
a fresh task ID and a placeholder image tag. It does not contact the
cluster. The search preview shows the first fault calculation. A live
search first requires an opening control and uses a separate delay plan
for each fault.

## Live operation

Use only a qualified, existing single-node `bfd-lab` from a clean Linux
checkout. Follow the [lab checks](design.md#recovery) first. The following
examples **create and restore test orders**. Use the actual, verified
local Docker context. A control runs once with all eleven delays at zero.
A [campaign](search-campaign.md) has its own opening and closing controls,
even if a separate control ran earlier. Enter the independently approved
plan hash at each fault prompt. Missing approval stops the campaign.

```sh
bash ops/run-optimizer-kind.sh --client-control --random-seed 42 \
  --context default --opt-in bfd-store --confirm create-and-restore-test-orders
bash ops/run-optimizer-kind.sh --client-bo --budget 6 --random-seed 42 \
  --context default --opt-in bfd-store --confirm create-and-restore-test-orders
```

The host builds the [image](../apps/optimizer/Dockerfile) once per
invocation, tags it with the Git revision and loads it into Kind.
The [launcher](../tools/optimizer_job.py) creates a unique namespace,
tokenless ServiceAccount without role bindings, deny-all NetworkPolicy,
immutable request ConfigMap and one Job. The host needs permission to
create these objects and inspect the resulting Job and Pod. The Pod
uses UID/GID 65532, a read-only root, no capabilities, runtime-default
seccomp, one CPU and 512 MiB limits. There is no retry. The Job has a
240-second deadline. NetworkPolicy enforcement depends on the CNI.
Do not assume traffic is blocked on an unverified Kind installation.

The [worker](../apps/optimizer/src/fault_discovery/worker.py) receives
only the task identity, protocol and build fingerprint for a control.
For a fault it receives the policy, budget, targets, prior commands and
deviations, a seed for stochastic policies and model parameters where
applicable. Protocol `optimizer-v2` supports Bayesian, random, grid and
frozen decisions for [comparisons](comparisons.md). Rebuild older images.
The worker reconstructs the policy in order.
Repeated fits add overhead as history grows. The host independently
recalculates the choice with the same algorithm. This detects drift
between builds but cannot rule out a shared algorithm error. The
existing store probes keep database checks with each owning service.
The Job gets no database passwords, Docker socket or kubeconfig.

## Export and interruption

The sole worker writes at most 4,096 bytes to its termination message.
The full training indices stay in the host decision record. The reply
includes their digest. The host checks resource identities, successful
termination, canonical JSON, request and result SHA-256, build fingerprint,
exact vector and decision metadata. Forecasts use the replay tolerances
of 1e-10 relative or 1e-12 absolute. Fingerprints cover optimizer sources,
the checked numerical lock, contracts, reference graph and example.
Hashes detect mismatches and corruption. They do not authenticate a
hostile image or cluster.

Look under `runs/optimizer-controls/<run-id>/optimizer/` or
`runs/searches/<search-id>/<step>/optimizer/`. The host saves
`intent.json` and creation UIDs, publishes `response.json` without
overwriting, reads it back and writes `verified.json` last. A missing
receipt, truncation, permission error or discrepancy stops admission.
The measurement archive follows the existing guarded trial path.

No automatic namespace deletion or Job TTL is configured. On interruption,
keep the namespace, inspect the saved UIDs and Pod termination message,
and preserve the local directory. Do not retry an uncertain trial.
Before manual cleanup, verify the exported bytes and receipt, back them
up and match the original namespace UID. Completed Pods can still be
garbage-collected by Kubernetes. Cluster retention alone is no backup.

Offline tests simulate Kubernetes. Actual scheduling, policy enforcement,
permissions, export and load recovery require separate lab qualification.
