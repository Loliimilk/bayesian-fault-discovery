# Replay a search without a cluster

Why did the fourth choice target Gateway alone? The third command produced
a synthetic breach above the cost cap. At that point 879 untried commands
met the cap. The next decision therefore maximized the probability of a
breach among those commands. The [example](../examples/search.json)
lets you check that transition and every other choice.

## Run the example

Use a clean checkout and CPython 3.12 with venv and pip. On Linux x86_64
or Ubuntu under WSL, run these commands from the repository root.
Installation uses the [hash-locked wheels](../apps/optimizer/requirements.lock).
After installation, both commands work offline.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install --require-hashes --only-binary=:all: -r apps/optimizer/requirements.lock
export PYTHONPATH=apps/optimizer/src
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
python -B -m unittest discover -s apps/optimizer/tests -v
python -B -m fault_discovery --client-space --budget 50 --random-seed 42
python -B -m fault_discovery --replay-client-bo examples/search.json
```

For Windows x64, use PowerShell in the same directory.

```powershell
py -3.12 -m venv .venv
$python = ".\.venv\Scripts\python.exe"
& $python -m pip install --require-hashes --only-binary=:all: -r apps/optimizer/requirements.lock
$env:PYTHONPATH = "apps/optimizer/src"
$env:OPENBLAS_NUM_THREADS = "1"
$env:OMP_NUM_THREADS = "1"
& $python -B -m unittest discover -s apps/optimizer/tests -v
& $python -B -m fault_discovery --client-space --budget 50 --random-seed 42
& $python -B -m fault_discovery --replay-client-bo examples/search.json
```

The first command after the tests describes the [delay grid](delay-space.md).
It checks the budget, permutes all 1,430 commands and reports the first
command, the order digest and the 880 commands within the cost cap. It
spends no budget. The value 50 is an example for inspection only.

Replay takes its own budget of six and seed 42 from the file. The two
controls are free. The program writes JSON to standard output only after
every check passes. A mismatch produces a nonzero exit status.

## Read the decisions

Each step lists the earlier fault IDs available at decision time, its
11 delay coordinates, the active targets in milliseconds, the phase and
its reason. The decision includes the training indices, eligible count,
tie count and, after initialization, the winning forecast and the
[two reference choices](search.md#what-changed-after-an-update).
The route scores and combined outcome belong to the current step.
They become available only after selection.

| Attempt | Phase | Active delays in ms | Synthetic deviation | Budget spent |
| ---: | --- | --- | ---: | ---: |
| 1 | start | Order 800, Catalog DB 50 | -0.60 | 1 |
| 2 | start | Inventory 1,500, Inventory DB 150 | -0.25 | 2 |
| 3 | first | Gateway 1,500, Payment DB 1,500 | +0.25 | 3 |
| 4 | cap | Gateway 1,500 | +0.50 | 4 |
| 5 | improve | Gateway 50 | +0.50 | 5 |
| 6 | coverage | Catalog 1,500, Pricing 1,500 | -0.20 | 6 |

Attempt 3 has four failures in 320 browse starts. Checkout has 318 starts
and no failures. The browse error margin is 0.0125 / 0.01 minus one,
or 0.25. Pooling the routes would hide this breach. The cheapest
possible nonzero command causes a synthetic breach on attempt 5, so
attempt 6 uses latent variance. Both controls pass, including the final
browse window with exactly 304 starts.

## What is verified

- The [replay code](../apps/optimizer/src/fault_discovery/replay.py)
  reads the checked-out [contract](../contracts/run.schema.json) and
  verifies the pinned registry and reference graph. The example uses
  all targets. The graph identifies the topology and no centrality
  filter is applied. The file's graph path is never opened.
- The stored order contains zero-based indices into the canonical grid.
  Replay regenerates the PCG64 permutation and checks it before selection.
  It creates a new search and calls `suggest()` before reading the current
  response. Expected choices and labels cannot train the model.
- Each operation has starts `A`, failures `F` and successful response
  times grouped as `[milliseconds, count]`. The example assumes a complete
  shared window from 5,000 ms inclusive to 45,000 ms exclusive relative
  to the anchor. Replay expands the bins and calls the existing
  [client scorer](client-scoring.md) separately for each route.
- IDs, commands, costs, phases, reference choices, counts and budget
  must match exactly. Forecasts and acquisition scores use relative
  tolerance 1e-10 or absolute tolerance 1e-12. The input digest covers
  the configuration and the ordered window and measurement pairs, so a
  change to the less affected operation is detectable even if the combined
  score stays the same. The digest is stored with the data and cannot
  authenticate its origin.

The portable format represents a complete synthetic series. Its
`comparison_eligible` flag illustrates the control rule on these inputs.
It provides no evidence of real recovery or comparative performance.
For raw measurement verification use [single-trial replay](guarded-trial.md#verification).
This command cannot resume a [campaign](search-campaign.md), create a
Job or inject a fault.
