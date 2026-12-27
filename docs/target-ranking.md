# Rank fault targets and audit filter coverage

The primary comparison uses **all eleven targets**. The optional filter
restricts which targets may receive a nonzero delay in a separate study.
The topology and coordinate order stay fixed in both cases.

## Reproduce the reference without a cluster

From the repository root, run

```sh
python3 -B tools/rank_targets.py reference
python3 -B tests/test_centrality.py -v
```

The first command verifies the pinned registry and route fixture. It prints
JSON with `source.kind = reference`. The tests include an independent
enumeration of shortest paths and a simulated archive replay. Neither
command submits a Kubernetes Job.

| Target | Raw credit | Normalized score | Eligible under the filter |
|---|---:|---:|:---:|
| Order | 5 | 5/90 | Yes |
| Catalog | 3 | 3/90 | Yes |
| Inventory | 3 | 3/90 | Yes |
| Pricing | 3 | 3/90 | Yes |
| Payment | 2 | 2/90 | No |
| Gateway | 0 | 0 | No |
| Catalog DB, Inventory DB, Pricing DB, Order DB, Payment DB | 0 each | 0 each | No |

### How to check the numbers

Take the union of the two [routes](dependency-graph.md) as a simple
directed graph. Follow each edge from caller to callee. Each HTTP or SQL
hop has length one, irrespective of traffic volume. A shared edge appears
once. For each ordered pair of distinct endpoints `s,t`, let `sigma(s,t)`
count shortest paths and `sigma(s,t;v)` count those with `v` strictly
inside. Unreachable pairs contribute zero.

```text
raw(v) = sum over s != t, s != v, t != v of sigma(s,t;v) / sigma(s,t)
B(v)   = raw(v) / ((n - 1) * (n - 2))
```

The [implementation](../apps/optimizer/src/fault_discovery/centrality.py)
uses Brandes' algorithm and exact fractions. For fewer than three nodes
all scores are zero. With eleven nodes the denominator is 90, including
unreachable pairs. No factor of two applies to ordered pairs.

For example, Order lies on the only shortest paths from Gateway to
Payment, Payment DB and Order DB. It also receives half credit for each
of Inventory, Pricing and their two databases because Catalog provides
an equally short path. This gives `3 + 4/2 = 5`. Payment lies between
each of Gateway and Order and its database, giving two credits.

Sort by decreasing score and keep the shortest prefix of at least two
targets (or all if fewer) that reaches 80% of total credit. Include
everyone tied at the cutoff. With zero total credit retain all targets
and return `null` for the undefined share. The report uses exact rational
strings. It lists selected and excluded targets in registry order.

Here the first three scores add to 11, below `0.8 * 16 = 12.8`. The
fourth brings the sum to 14. The retained share is **14/16 = 87.5%**.
This measures shortest-path credit only. It cannot estimate the fraction
of failures discoverable. Gateway has no incoming edge and the databases
have no outgoing edge, so none can be an intermediate vertex. A failure at
any of them can still disrupt requests. Payment also remains on the
checkout path even when excluded as an injection target. No edge is deleted.

## Reproduce a control on a dedicated lab

This optional path writes data. Use a clean committed checkout in Bash on
Linux amd64, a verified local Docker context (shown as `default`), and
one idle lab. Complete the [platform](platform.md) and [resource](footprint.md)
checks first. Run the following installation steps only on a fresh lab.
Stop at any failed check. For an existing lab use the status and verification
commands in the linked guides before proceeding.

```sh
bash ops/bootstrap-kind.sh up --context default
bash ops/bootstrap-kind.sh status --context default
```

Run the [node repeatability check](kind.md#check-repeatability) before
installing [databases](kind-databases.md), [services](kind-store.md) and
[monitoring](telemetry.md).

```sh
python3 -B tools/kind_databases.py install --context default
python3 -B tools/kind_databases.py verify --context default
python3 -B tools/kind_store.py install --context default
python3 -B tools/kind_store.py status --context default
python3 -B tools/kind_telemetry.py install --context default
python3 -B tools/kind_telemetry.py verify --context default
```

Allow at least 70 seconds of steady state. Check [readiness](readiness.md),
then create a [zero-delay trial](trial-evidence.md).

```sh
python3 -B tools/check_platform.py ready --context default
python3 -B tools/record_run.py init --seed 42
```

Set `RUN_ID` to the returned `run_id`. Retain the receipt digests separately.

```sh
python3 -B tools/record_run.py ready "$RUN_ID" --context default
python3 -B tools/kind_load.py plan "$RUN_ID"
```

Check the passing receipt and the two schedules. **Only with authorization
to create up to 720 test orders**, submit one [control Job](load.md).
It injects no fault. Never resubmit the same ID.

```sh
python3 -B tools/kind_load.py submit "$RUN_ID" --context default --confirm create-test-orders
```

Keep the printed `archive_sha256` separately as `ARCHIVE_SHA256`. Preserve
a failed attempt and stop. For a passing control, replay the [archive](control-evidence.md)
and [freeze the graph](dependency-graph.md) once.

```sh
python3 -B tools/kind_load.py verify "$RUN_ID" --expect "$ARCHIVE_SHA256"
python3 -B tools/freeze_topology.py "$RUN_ID" --expect "$ARCHIVE_SHA256"
```

Save the returned `graph_sha256` separately as `GRAPH_SHA256`. Use the
digest of the entire snapshot here. Ranking replays the archive and
checks the snapshot byte for byte without contacting Kubernetes.

```sh
python3 -B tools/rank_targets.py control "$RUN_ID" \
  --archive-sha256 "$ARCHIVE_SHA256" --graph-sha256 "$GRAPH_SHA256"
```

Expect `source.kind = control`. Compare `topology_sha256`, `ranking` and
`filter` with the reference output. Agreement follows from the required
contract checks. It does not validate the filter's discovery performance.
Failure produces no ranking and never falls back to the reference.

### Check the two client scores by hand

Use the verified `runs/load/<run_id>/<capture_id>.events.jsonl`. For
each operation separately, pair starts and terminals by operation and
iteration. Count starts `A` in `[setup + 20 s, setup + 60 s)`, including
their terminals through the five-second deadline. Apply the [capture
rules](client-capture.md). Count confirmed failures `F` and successful
responses `G` (200 for browse and 201 for checkout within the deadline).
Missing terminals invalidate a score. A timeout counts as a failure.

For each valid operation with starts, sort successful `elapsed_ms` values.
Take rank `ceil(0.99 * G)` starting at one for `L`. Count times strictly
above 500 ms as `H`. Check `A = F + G`. Compute
`K = int(100 * F > A or 100 * H > G)` and
`D_op = max(100 * F / A, L / 500) - 1`. When all starts failed, `L` is
undefined and `D_op = 99`. Check the two rows in `score.json` under
`operations` against the [worked example rules](client-scoring.md).
The overall score is the larger of the two valid deviations. A passing
control requires no breach and at least 304 starts on **each** operation,
plus the monitoring and journal checks.
