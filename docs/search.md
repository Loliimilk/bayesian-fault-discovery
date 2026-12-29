# A fixed budget for Bayesian, random and grid search

[ClientSearch, RandomSearch and GridSearch](../apps/optimizer/src/fault_discovery/search.py)
choose one delay command at a time. Each keeps its own decisions and
outcomes in memory. None of these policies submits Kubernetes Jobs or
authorizes a trial.

## Random search without replacement

Random search draws a uniform permutation of the same nonzero commands
used by Bayesian search. It follows that order for the entire budget.
No forecast, score or cost changes which command comes next. A breach
on the first attempt still leaves the rest of the budget available.

The sampling unit is a complete command. The store has 55 single-target
commands and 1,375 pairs. A uniform draw therefore selects a pair with
probability 1,375/1,430 (about 96.2%). Giving singles and pairs equal
probability would change the baseline. Each command has probability
`B / 1430` of appearing in the first `B` planned positions. A safety stop
can shorten the sequence actually measured.

To print an offline plan, activate the [optimizer environment](gaussian-process.md#run-the-tests)
or use the [container](optimizer-job.md#offline-use) from the repository root.

```sh
python -B -m fault_discovery --plan-client-random --budget 6 --random-seed 73
bash apps/optimizer/run-in-container.sh --plan-client-random --budget 6 --random-seed 73
```

The JSON report has `plan_only: true`. Each step lists its position,
command ID, full delay vector, active targets, cost and cost-cap flag.
`order_sha256` covers the ordered command IDs for the full grid.
Increasing the budget with the same seed extends the prefix. This
command neither records measurements nor schedules Kubernetes Jobs.

For a comparison, assign independent seeds to the methods in advance.
Reusing a seed would couple the random prefix to the Bayesian start.
The caller supplies each seed. Start each search with a fresh instance
of `RandomSearch(space, budget=B, seed=seed)`. Both policies use the same
[outcome rules](#outcome-boundary). A random decision has phase
`random`, no training indices and no fitted model. Use the
[comparison scheduler](comparisons.md) to run the methods together.

## Grid search

Use `GridSearch(space, budget=B)` for the full eleven-target registry.
It follows a [fixed traversal](grid-search.md) with no seed, model or
target filter. Like random search it records observations without using
their scores to choose later commands. Its decision phase is `grid`.

## Order and budget

Choose a positive integer budget no larger than the selected pool.
For Bayesian and random search, supply an unsigned 32-bit seed.
A local NumPy PCG64 generator permutes
indices of the full [delay grid](delay-space.md) once. A target filter
removes commands from this permutation without changing the order of the
others. Costs and model coordinates always refer to the full registry.
Keep the actual order, seed, registry, package versions and model settings
with any run that must be reproducible.

Any policy can exhaust its pool. A comparison of search
efficiency should leave untried commands. For the [store](design.md#search-comparison)
use a common budget below 1,430 for the full-grid comparison and at most
170 when comparing full and filtered search.

Call `suggest()` for a decision. Repeated calls return the same pending
decision without charging any attempts. Each confirmed fault attempt
removes its command permanently, even when the measurement is unusable.
All three methods continue after a breach. At the budget limit `suggest()`
returns `None`. A guarded result requiring review also stops recommendations.

## Bayesian decisions

1. Use the seeded order until two usable responses are available.
2. On the next request, fit the [Gaussian process](gaussian-process.md) to
   usable observations only. Apply the [ranking rules](acquisition.md) to
   the remaining commands. The decision records the one-based indices of
   usable attempts, the phase, pool sizes, best breach cost and winning
   forecast. During initialization the indices identify usable responses
   so far and the forecast is absent.

## What changed after an update?

The first fit preserves forecasts for every remaining command in tie
order. It also freezes a complete ranking. Initially eligible commands
come first, followed by the other commands in descending order of initial
latent variance with the same 12-place rounding and tie order.

| Decision field | Forecasts | Selection rule |
| --- | --- | --- |
| `selected` | All usable responses | Current phase, cost and eligible set |
| `shadow` | First two usable responses | Same current phase, cost and eligible set |
| `frozen` | First two usable responses | First untried command in the original ranking |

Neither reference spends budget. A different frozen choice can reflect a
change in the goal. A different shadow choice isolates the effect of
updating the posterior at the same decision. These diagnostics share the
actual history. In the [adaptation study](comparisons.md), `FrozenSearch`
uses two observations from its own trials to construct the initial
ranking. It records subsequent outcomes without updating that ranking.

## Try a synthetic example

From the repository root, use the [optimizer environment](gaussian-process.md#run-the-tests).
Run the following Python with the store registry.

```python
import json
from pathlib import Path
from fault_discovery.fault_space import DelaySpace
from fault_discovery.gaussian_process import GPParameters
from fault_discovery.search import ClientSearch

data = json.loads(Path("contracts/targets.json").read_bytes())
space = DelaySpace(data["profile"], tuple(t["name"] for t in data["targets"]))
for third in (-0.90, -0.05):
    search = ClientSearch(GPParameters(space), budget=5, seed=42)
    for i, d in enumerate((0.5, 0.1, third), 1):
        choice = search.suggest()
        search.observe(choice.command, d, run_id=f"example-{i}")
    fourth = search.suggest()
    print(fourth.phase, fourth.eligible, fourth.command.delays_ms)
```

Both branches start with the same commands and select a 50 ms Order delay
third. Only the third signed deviation changes. In both branches the
fourth decision has 538 eligible commands in the `improve` phase and a
unique winner. The model selects Order at 800 ms for the first branch
and 400 ms for the second. Both references keep Catalog DB at 50 ms.
This [test](../apps/optimizer/tests/test_search.py) demonstrates sensitivity
to the observed value. It provides no evidence of faster discovery.

## Outcome boundary

Use `observe(command, deviation, run_id=...)` for already adjudicated
offline data. A numeric zero is usable. `None` means a confirmed, charged
attempt without a usable response. Run IDs must be unique within a search.
An unexpected command or invalid response leaves the decision pending.

For a [guarded trial](guarded-trial.md), use `observe_trial(result, archive)`
with the final receipt and an independently verified archive replay.
A confirmed and recovered attempt flagged for review spends one unit,
adds no training row and stops the search. Controls belong to the outer
coordinator. They never enter the candidate set or spend search budget.

An exception, missing receipt or uncertain start requires the caller to
stop and reconcile the external attempt ledger. A pending decision is
not permission to resubmit. The in-memory history cannot replace durable
start records, recovery checks or opening and closing load controls.
The [campaign coordinator](search-campaign.md)
journals these decisions and enforces the control and stop rules across trials.
For a complete example with both controls, [replay the synthetic search](search-replay.md).
