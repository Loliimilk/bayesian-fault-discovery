# Deterministic grid search

The [grid policy](../apps/optimizer/src/fault_discovery/search.py) visits
each of the [1,430 nonzero commands](delay-space.md) once. A budget of
`B` takes the first `B` commands in the same fixed order. Trial outcomes
can stop the search for safety but cannot change that order.

## Inspect a plan

From the repository root, use the [optimizer environment](gaussian-process.md#run-the-tests)
or the [offline container](optimizer-job.md#offline-use).

```sh
python -B -m fault_discovery --plan-client-grid --budget 26
bash apps/optimizer/run-in-container.sh --plan-client-grid --budget 26
```

Choose a budget from 1 through 1,430. This command rejects a seed.
It prints a JSON plan without submitting a trial or recording outcomes.
The live launcher currently supports controls and Bayesian search only.

## Why this order?

The grid has 55 singles and 1,375 pairs. Listing singles first would
exclude pairs entirely at budgets up to 55. Sorting by delay would favor
one end of the range. Instead, each block of 26 preserves the 1:25
ratio and includes every ordered combination of two positive delays.
The single occupies slot 13, the earlier of the two middle slots.
At any prefix the number of singles differs from `B / 26` by at most
one half. A budget below 13 still contains only pairs.

The following counts follow from the schedule. They describe planned
inputs, not observed breaches or estimates of discovery performance.

| First commands | Singles | Pairs | Distinct targets | Commands within the cost cap |
| ---: | ---: | ---: | ---: | ---: |
| 5 | 0 | 5 | 10 | 3 |
| 6 | 0 | 6 | 11 | 4 |
| 26 | 1 | 25 | 11 | 16 |
| 1,430 | 55 | 1,375 | 11 | 880 |

In a complete block each row uses all five first doses. The second
dose differs from the first by a different index shift in each row.
This covers all 25 ordered dose pairs. The [cost cap](delay-space.md)
excludes nine combinations containing 1,500 ms and the 800/800 ms
combination. The other 15 pairs and the single qualify.

## Reconstruct the traversal

The [implementation](../apps/optimizer/src/fault_discovery/grid.py)
identifies this rule as `round-robin-11-v1`. All indices below start
at zero except the pair offset and the slot within a block.

1. Number targets 0 through 10 in [registry order](../contracts/targets.json).
   Index the five positive delays as `[400, 150, 800, 50, 1500]` ms,
   starting at the median and alternating lower and higher ranks.
2. Visit blocks `b = 0..54` and rows `r = 0..4` in ascending order.
   The center is `c = (5b + r) mod 11`. Each row pairs the other ten
   targets, visiting offsets `k = 1..5` in ascending order.
3. Assign dose index `a = (k - 1 + r + b) mod 5` to target
   `(c - k) mod 11` and index `(a + r + 1) mod 5` to target
   `(c + k) mod 11`. Keep that orientation even across index zero.
   All inactive coordinates remain zero.
4. Just before offset 3 in row 2, insert the single on the idle
   center target with dose index `b mod 5`. The counters above fully
   determine the order. Equal costs or scores never break ties.

For example, the first pair is Payment DB at 400 ms and Catalog at
150 ms. The first five pairs cover all targets except Gateway. The
sixth includes Gateway. This early coverage does not guarantee equal
exposure to each service, database or route in a short search.

## Coverage and audit

Each unordered pair has a unique center modulo 11 and an offset from
1 through 5. It returns every 11 rows. Since 11 and 25 are coprime,
its 25 visits cover all combinations of `r` and `b mod 5`. The dose
index difference determines the row and the first dose then determines
`b mod 5`. Hence each pair receives all 25 dose combinations once.
The single target advances by five modulo 11 each block, while its
dose advances by one modulo five. These cycles cover all 55 singles.
The generator removes each command from the canonical pool and rejects
duplicates, unknown commands or leftovers.

The plan's `order_sha256` covers the ordered IDs of the entire grid.
`steps` lists the requested prefix. The `prefixes` summaries cover
positions 1, 5, 6, 13, each complete block and the final budget when
reached. `by_cost` and `within_cap` count commands. `by_target` and
`by_delay_ms` count active coordinates, so a pair contributes twice.
The top-level `within_cap` refers to the entire grid.

Keep the traversal version, registry, budget and order digest with a
comparison. Changing registry order can change early results. Repeated
searches with the same budget revisit the same prefix. Report this
limitation when comparing against [random and Bayesian search](search.md).
