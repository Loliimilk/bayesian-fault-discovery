# Check an idle lab before a trial

Use this check after deploying the [store](kind-store.md) and
[Prometheus](telemetry.md) from the same clean Git revision. Use the
original Linux account, working directory and Docker context. Keep all
clients stopped and allow at least 70 seconds of steady state. Replace
`default` only with the verified active context.

```sh
python3 -B tools/check_platform.py ready --context default
```

Exit code 0 means the observed state passed these checks. Any failure
blocks admission. Read the failed check, resolve the cause and run the
whole command again. The command prints to the terminal. It does not
create a run directory, load images, install resources, reset a database,
submit a checkout or apply a fault.

**Use a clean baseline.** The separate `kind_store.py accept` command
leaves one order and one authorization. This check must reject that
state. Use an independently initialized lab or a verified restoration
before proceeding. An empty Order journal is expected. An empty product
catalog is an error.

## What the gate checks

1. Reuse the [platform checks](platform.md) for client hashes and versions,
   Docker context and engine, host memory, disks and clocks. Acquire the
   existing lab lock without creating a missing state directory or lock.
   Check the private kubeconfig, node, namespace UID and checkout ownership.
2. Reject active, pending or terminating Jobs in the dedicated cluster.
   If Chaos Mesh resource definitions are present, reject existing chaos
   objects, schedules and workflows across namespaces. The sole exception
   is [verified empty per-pod state](delay-session.md#verify-removal).
   Failed discovery stops the check. Chaos Mesh is optional at this stage.
3. Verify six Deployments, five StatefulSets, their Services, endpoints,
   dedicated volumes and the separate monitoring Pod. Require one updated
   replica per controller and an observed generation matching the desired
   one. A paused or unfinished rollout fails even when an old pod is Ready.
4. Compare clocks for the Kind node, six application pods, five PostgreSQL
   servers and Prometheus against the Linux caller. Each comparison includes
   request latency in the five-second bound. A wall clock jump greater than
   250 ms relative to monotonic time also fails the gate.
5. Read the five databases through their own application logins. Check
   PostgreSQL 16, table ownership, role restrictions, migrations 1 and 2,
   unique migration IDs and all [initial rows](databases.md). Compare
   contents even when row counts match. Limit each read to the expected
   count plus one. The transaction uses repeatable read, read-only mode
   and a three-second statement timeout. Order and Payment use these
   internal reads and the existing SQL readiness observations.
6. Read the last complete [telemetry window](telemetry.md). The gate
   compares 57 raw series over 60 seconds ending five seconds before the
   Prometheus time sample. Any observed HTTP counter must be unchanged and
   match its service's scrape timestamps. A never-used counter can be absent.
7. Recheck the lab, workload identities, restart counts, volumes, collector
   and resource conditions. Stop if the query and final checks take over
   15 seconds. The command releases its lock and loopback port on exit.

## Resource rules

The [host screening limits](footprint.md) are provisional. The node check
uses the existing Kind container to read Linux counters and cgroup v2
memory events. It requires the smaller of available engine memory and
remaining cgroup memory, when capped, to be at least 1.5 GiB. Keep 2 GiB
free on the Kind filesystem and on each database backing filesystem.
The latter assumes the [local provisioner](kind-databases.md) shares
node storage. These readings cannot be added together. Check the physical
Docker backing drive separately when using a virtual disk.

Memory, disk and PID pressure conditions must explicitly be false.
A recorded cgroup OOM, a current or last OOM termination, an increase in
memory high events or a change in swap page counters blocks admission.
The cgroup OOM counters cover the lifetime of the Kind container. Swap
activity can originate outside the store. A failure warrants inspection
and does not identify a faulty service by itself.

Require 70 seconds since both the running container start and the last
Ready transition. This covers the 60-second window, scrape delay and
clock allowance. A passing result is a point-in-time screen. Checks across
databases are sequential, and the lock covers only cooperating local tools.
Traffic or external changes after the last observation can escape detection.
Rerun immediately before use. Recovery under load and the capacity to
sustain both request streams still require separate qualification.

## Offline verification

```sh
python3 -B tests/test_readiness.py -v
```

The tests use synthetic Kubernetes objects, query results, SQL connections
and resource counters. They cover a healthy inventory and isolated failures
without a running cluster. The live command requires permission to read
cluster objects, run the fixed internal probes via `exec` and forward the
Prometheus loopback port. It never requests additional permissions.
