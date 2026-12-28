# Inspect the delay space

A command specifies the delay in integer milliseconds at every position
in the [target registry](../contracts/targets.json). The primary search
uses all eleven targets. A filter limits where a delay can be nonzero.
It preserves the length and meaning of every vector.

## Inspect offline

Run from the repository root with Python 3.10 or later. These commands
read local files and print JSON. They never submit a Job or apply a delay.

```sh
python3 -B tools/inspect_space.py
python3 -B tools/inspect_space.py --ranked-reference
python3 -B tools/inspect_space.py --targets order payment-db
```

| Eligible targets | Singles | Pairs | Nonzero commands | Within cost cap |
|---|---:|---:|---:|---:|
| All 11 | 55 | 1,375 | 1,430 | 880 |
| Catalog, Inventory, Pricing and Order | 20 | 150 | 170 | 110 |
| Order and Payment DB | 10 | 25 | 35 | 25 |

The second command uses the [reference ranking](target-ranking.md).
The third is a manual example. If you have a [verified control graph](dependency-graph.md),
use the run ID and the two separately retained digests to replay it offline.

```sh
python3 -B tools/inspect_space.py --ranked-control "$RUN_ID" "$ARCHIVE_SHA256" "$GRAPH_SHA256"
```

An invalid control stops the command before any rows are printed.
Check `selection_source` in the summary to distinguish full, manual,
reference and control selections. The control used to establish the
graph is distinct from the zero vector in the report.

## Check the enumeration

Each eligible target has five positive levels, 50, 150, 400, 800 and
1,500 ms. Zero marks an inactive target. For `s` eligible targets there
are `5s` single delays. Each unordered pair has 25 assignments, including
equal doses. Swapping unequal doses changes the command because the
two positions identify different workloads.

```text
N(s) = 5s + 25s(s - 1)/2
```

The [generator](../apps/optimizer/src/fault_discovery/fault_space.py)
visits single positions first, then pairs of increasing indices. It
assigns doses in ascending order with the last position changing fastest.
It never scans the full Cartesian product of eleven coordinates.
The all-zero control is returned separately and spends no search budget.
Enumeration order is for reproducible inspection. Search policies choose
the execution order separately.

Append `--commands` for one JSON object per line, excluding the control.

```sh
python3 -B tools/inspect_space.py --targets order payment-db --commands
```

For example, delaying Order by 150 ms and Payment DB by 400 ms yields
`[0,0,0,0,150,0,0,0,0,0,400]`. Reversing the names on the command line
produces the same list in the same order. Unknown or repeated names are
rejected. The Python API rejects off-grid values, floats, booleans,
shortened vectors and more than two nonzero positions.

## Check intervention cost

The [design](design.md) gives equal weight to the fraction of targets
affected and the root mean square of normalized delays. Let `n` be the
full registry size, `k` the number of positive delays, `M = 1500` ms
and `S` the sum of squared delays in milliseconds squared.

```text
C  = k / (2n) + sqrt(S / n) / (2M)
C* = 1 / (2n) + 1 / (2 sqrt(n))
```

For the store, `n = 11` even if only four targets are eligible. A 150 ms
delay at Payment costs about 0.060530. One 1,500 ms delay defines the
inclusive cutoff `C*` of about 0.196210. All singles qualify. The zero
control costs zero and is excluded from the count of low-cost faults.

For a pair, `C <= C*` reduces to `sqrt(S) <= M (1 - 1/sqrt(n))`.
Squaring and rearranging gives `g = (n + 1) M² - n S >= 2 M² sqrt(n)`.
The code checks `g >= 0` before comparing `g² >= 4 n M⁴` with integers.
This keeps the decision independent of display precision.

On the eleven-target grid, the largest qualifying pair is 800 and 400 ms
in either order. Two 800 ms delays exceed the cap, as does any pair with
a 1,500 ms delay. Each unordered pair of targets therefore contributes
`4 × 4 - 1 = 15` qualifying assignments. This gives `55 + 55 × 15 = 880`
for the full set and `20 + 6 × 15 = 110` for the reference filter.

The summary reports `cost_cap` and `within_cap` counts. With `--commands`,
each row includes its `cost` and a Boolean `within_cap`. Both sides of the
cutoff remain available to search. These numbers characterize planned
interventions. They cannot establish whether a request will fail.

## Export controller input

Keep the command in integer milliseconds for identity, scoring and trial
records. Only call `delays_seconds` at the controller boundary. It returns
a fresh map containing every requested target, including inactive zeros.
Omitting the selection returns all eleven keys. Dropping an active target
raises an error. This example runs offline from the repository root.

```python
import sys
sys.path.insert(0, "tools")
from inspect_space import store_space
from fault_discovery.fault_space import DelayCommand

space = store_space()
command = DelayCommand(space, (0, 0, 400, 0, 1500, 0, 0, 0, 0, 0, 0))
selected = ["catalog", "inventory", "pricing", "order"]
assert command.delays_seconds(selected) == {
    "catalog": 0.0, "inventory": 0.4, "pricing": 0.0, "order": 1.5,
}
```

## Compare two lists

Each `command_id` contains `delay-v1`, a SHA-256 digest of the profile
and full ordered registry, and all comma-separated integer delays,
separated by colons. The registry digest uses the ASCII bytes of
`json.dumps([profile, target_order], separators=(",", ":"))` with no
trailing newline. The same vector keeps its ID across selections.
The summary's `ordered_ids_sha256` hashes the nonzero IDs in generation
order, each followed by one LF byte. The two-target example is an ordered
subsequence of the full list.

The [trial recorder](trial-evidence.md) accepts the same `delays_ms` list.
Its `scenario_sha256` also binds the streams, generator, graph and data
snapshot. A `run_id` identifies a particular attempt. Keep all three
identities distinct. Candidate counts describe possible interventions.
Their effects require measurements.
