# Schedule independent search comparisons

A block gives each participating method one fresh [search](search-campaign.md)
with the same budget of nonzero trials. Each search has its own opening
and closing load controls. The unit of comparison is a search inside a
block. Requests within a trial are dependent observations.

## Preview without a cluster

Activate the [locked Python environment](gaussian-process.md#run-the-tests).
From the repository root, choose one of the following example schedules.
The budgets and block counts illustrate the interface. They do not specify
a sample size for an experiment.

```sh
bash ops/run-comparison-kind.sh --preview --study methods --blocks 6 --budget 6 --master-seed 73
bash ops/run-comparison-kind.sh --preview --study graph --blocks 2 --budget 6 --master-seed 73
bash ops/run-comparison-kind.sh --preview --study adaptation --blocks 2 --budget 6 --master-seed 73
```

The [planner](../tools/comparison_plan.py) returns JSON with the ordered
rows, target sets, seeds, block positions, candidate counts, software
fingerprints and planned totals. Keep the output and its `schedule_sha256`.
This digest uses the canonical schedule JSON with sorted keys, compact
separators and one final newline. The preview envelope is excluded.

| Study | Searches per block | Question | Budget per search |
| --- | ---: | --- | --- |
| `methods` | 3 | H1 and H2 share the same BO, random and grid searches. How early and how cheaply can each find a breach? | 1–1,429 |
| `graph` | 2 | H3 compares BO on all 11 targets with BO on the four retained targets. | 1–170 |
| `adaptation` | 2 | What changes when BO keeps updating instead of following its own first ranking? | 4–1,429 |

With `R` blocks, `M` methods and budget `B`, plan for `R * M * B` faults
and `2 * R * M` controls. The first example schedules 108 faults and 36
controls. A separate control used to establish a graph is outside this
budget. The scheduler reports planned counts separately from completed
searches. A failed gate can shorten any schedule.

To rehearse the decision sequence offline, replace `--preview` with
`--simulate-block 1`. Rehearsal supplies a constant artificial deviation
of zero, lists control slots and charges each synthetic fault once.
It cannot measure recovery, qualify a lab or establish a method's
performance. It does not create physical records.

## Order and seeds

A master seed is an unsigned 32-bit integer. NumPy SeedSequence uses
the master seed, a study identifier and a block index. Index zero
seeds PCG64 for the order. The other indices start at one. Method
seeds are assigned by identity before applying the execution order.
Keep the actual seed table. A collision across independent streams
stops planning.

- For three methods, rotate a shuffled ordering three times and then
  rotate its reverse three times. Each group of three covers every
  position once per method. Six blocks cover all six orders.
- For two methods, pair each shuffled ordering with its reverse.
  Incomplete cycles are allowed. Inspect `positions` and
  `complete_order_cycles` for residual imbalance.
- The main comparison assigns separate streams to BO and random search.
  Grid has a manifest seed because the trial schema requires one.
  Its `policy_seed` is null and its [traversal](grid-search.md) is fixed.
- In the paired studies two searches share a block seed. Each still
  measures its own commands and receives no observations from the other.
  A filtered permutation keeps the relative order of shared commands.
  Its first two commands can differ from the full search.

The frozen policy acquires its own first two usable observations and
uses the [first-fit ordering](search.md#what-changed-after-an-update)
for the remaining attempts. It never uses the reference choices logged
by a different search. The first updated choice can occur at attempt
four. A first breach at four still ties a miss for a time measure
capped at four. Allow at least five attempts to study that distinction.
The comparison includes changes in eligibility and cost objectives
as well as changes in predictions. It cannot isolate posterior updates
alone.

## Graph evidence

A graph preview without `--control` uses the pinned reference and
cannot authorize a live study. For a live plan, append
`--control RUN_ID ARCHIVE_SHA256 GRAPH_SHA256` to both preview and execution.
Use the [verified control and frozen graph](target-ranking.md) from the
same revision with a successful recovery receipt. The launcher checks
that evidence again under the lock. Both bracketing controls of each
graph search must reproduce the selected topology.

The schedule reports excluded nodes, active support types, and numbers
of commands within the common [cost cap](delay-space.md). The reference
filter keeps Catalog, Inventory, Pricing and Order. It removes Gateway,
Payment and all five databases. This removes every database-only and
mixed service/database intervention. All eleven cost coordinates remain
in use. At budget 170 the filtered search exhausts its pool. A smaller
budget leaves choices untried in both arms. Changes in discovery can
reflect the loss of entire failure types.

## Live operation and interruptions

Use only a qualified, dedicated lab and a clean checkout. Read the
[Job requirements](optimizer-job.md#live-operation) first. Live operation
creates test orders, runs load and injects approved delays. To run,
retain the same schedule options and replace `--preview` with
`--execute PLAN_SHA256 --context CONTEXT --opt-in bfd-store --confirm create-and-restore-test-orders`.
Each fault still requires independent review of its specific delay plan.

The [executor](../tools/run_comparison.py) holds one lab lock, verifies
the source and namespace, and requires the same worker protocol for
every method. It opens `runs/comparisons/<schedule_sha256>/` exclusively.
The directory retains `schedule.json`, `environment.json`, and an
`expected.json` in each numbered slot before its search starts.
A slot points to the search UUID in `runs/searches/`. Each search writes
its own decisions, load evidence references, costs and outcomes.
An ineligible search stops the schedule. Earlier eligible searches in
an incomplete block do not constitute a paired comparison.

```sh
bash ops/run-comparison-kind.sh --inspect PLAN_SHA256
```

Inspection reads the stored plan and checks slot identities and summaries.
For an outstanding search it checks the latest decision, manifest and
optimizer receipt. With a retained archive digest it replays the export
and checks available recovery evidence. Keep the same checkout and
artifact tree for replay. A missing receipt leaves the export unverified.
An unknown fault start has a null debit. It is never refunded or retried
automatically. Inspection cannot authorize another start or certify
current lab health. Preserve all records for manual review.
