# Freeze the store dependency graph

Use a successful zero-delay [control archive](control-evidence.md) to
establish the graph before selecting any fault targets. Run the following
commands offline at the revision that produced the archive. Use the run ID
and the archive digest saved independently at collection time.

```sh
python3 -B tools/freeze_topology.py "$RUN_ID" --expect "$ARCHIVE_SHA256"
```

Save the printed `graph_sha256` separately as `GRAPH_SHA256`. The file
`runs/graphs/<run_id>.json` binds the graph to the archive, trial manifest,
source revision, reference, generator Pod UID and client window. Its
`topology_sha256` covers only the profile, ordered nodes, edges and route
membership. The original trial keeps its reference input unchanged.
To check the saved file without writing anything, run

```sh
python3 -B tools/freeze_topology.py "$RUN_ID" --expect "$ARCHIVE_SHA256" --verify "$GRAPH_SHA256"
```

| Exit | Result |
|---|---|
| 0 | Created the snapshot once, or reproduced the saved bytes and digest. |
| 1 | Invalid or unavailable evidence, digest mismatch, or an attempt to overwrite a snapshot. |
| 2 | Evidence was readable but the control or graph checks failed. Inspect `problems`. No snapshot was written. |

## Three independent checks

1. **Configuration.** Read the store namespace's Deployments, StatefulSets
   and Services. Resolve `*_HOST`, HTTP `*_URL` and `PGHOST` locally against
   Service names and namespace-qualified DNS. Check selectors, owner labels,
   TCP ports and workload and Service UIDs against the preflight inventory.
   The archive stores the derived edges and bindings without raw environment
   values. Offline replay relies on this extraction by the collector.
2. **Activity.** Read raw [store counters](metrics.md) from Prometheus.
   Require successful Gateway traffic for both public operations and
   independently count each caller's outgoing edges by route. Ignore k6,
   probes and scrapes. A successful response is 200 for browse and reads,
   201 for checkout and payment creation, and `ok` for a database scope.
3. **Contract.** Compare configured edges with the union of the
   [reference routes](../tests/fixtures/store-11-v1.graph.json) and observed
   edges with each route separately. Check identity and ownership against
   the [target registry](../contracts/targets.json). Missing and unexpected
   edges are reported explicitly. The reference cannot supply missing calls.

| Coverage | HTTP | SQL | Total |
|---|---:|---:|---:|
| Browse | 3 | 3 | 6 |
| Checkout | 4 | 4 | 8 |
| Distinct edges across 11 nodes | 7 | 5 | 12 |

Inventory and Pricing each access their own database on both routes.
A browse-only capture cannot establish the Order or Payment paths.

## What counts as evidence

Use the half-open client window from setup plus 20 seconds to setup plus
60 seconds. Each store target needs at least seven successful `up` samples
with gaps of at most six seconds, including the window boundaries. Match
the caller, Pod name and UID and align each active series to its scrape
timestamps. Require a positive increase between in-window samples.
A nonzero historical total alone proves nothing about this window.
A reset, duplicate, incomplete series, unattributed activity or an edge
with only failures blocks publication. This conservative rule can reject
a series first created partway through the window.

Replay both client scores and check the recorded monitoring and journal
verdicts. A valid score alone does not qualify a graph. Route labels
describe aggregate activity in an isolated control. They cannot trace
one request end to end or establish causality. No traffic outside the
two measured routes is required for coverage.

Deploy the matching store revision before collecting the control.
Archives collected without route labels and the configuration snapshot
remain readable with their original verifier but cannot supply this graph.
For an offline check, run `python -B tests/test_topology_sources.py -v`.
It uses loopback HTTP handlers, a test database driver, rendered resources
and simulated scrape times and client records.
