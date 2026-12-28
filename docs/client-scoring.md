# Score a pair of client operations

The [scorer](../apps/optimizer/src/fault_discovery/client_score.py) applies
the [SLO definition](design.md#scoring) to classified outcomes from the same
observation window. It runs offline with the Python standard library.

## Worked example

Suppose Browse has 320 successful responses at 240 ms. Checkout has 316
successful responses at 420 ms and four confirmed failures. Run this
example from the repository root in Python.

```python
import sys
sys.path.insert(0, "apps/optimizer/src")
from fault_discovery.client_score import Window, score_trial

trial = score_trial(
    browse=Window(starts=320, failures=0, success_ms=(240,) * 320, issue=None),
    checkout=Window(starts=320, failures=4, success_ms=(420,) * 316, issue=None),
)
print(trial["breached_operations"], trial["K"], trial["D"])
```

| Operation | Failure rate | Successful p99 | K | Deviation |
|---|---:|---:|---:|---:|
| Browse | 0% | 240 ms | 0 | -0.52 |
| Checkout | 1.25% | 420 ms | 1 | 0.25 |

The output is `['checkout'] 1 0.25`. Pooling the counts would produce
4/640, or 0.625%, hiding the checkout breach.

## Input contract

Supply a separate `Window` for each operation. Count starts independently
of terminal events. Include a request if it started inside the common
window, even if it finished after the right boundary. Count each confirmed
failure once. Pass successful elapsed times as a tuple of integer
milliseconds from 0 through 5,000. A confirmed timeout is a failure.
A missing terminal leaves the outcome unknown.

The caller must validate identity, timing, outcome classification and
schedule coverage. Set `issue=None` only after those checks pass, including
an explanation for any missing starts. Otherwise pass a reason such as
`"unexplained_gap"`. Pass `None` for a completely missing operation.
The [k6 accounting check](load.md) alone cannot establish these conditions.
Use the [capture reader](client-capture.md) to check raw k6 files.

## Interpreting the result

- `operations` retains both records. Each has starts `A`, confirmed failures
  `F`, successes `G` and successes slower than 500 ms `H`. Counts from
  invalid records are diagnostic only. An evidence issue or a mismatch
  between `A` and `F + G` sets `V = 0` and withholds the score.
- `V = 1` denotes consistent, caller-verified evidence. A verified empty
  window has zero starts and no score. An absent window has unknown counts.
- `E = F / A` and `J = H / G` have different denominators. A breach
  requires `100 F > A` or `100 H > G`. At exactly 1% the corresponding
  condition passes. A 500 ms success is within the latency target.
- `L_ms` is the successful latency at one-based rank `ceil(0.99 G)`.
  Exactly `floor(G / 100)` observations follow that rank. The percentile
  exceeds 500 ms precisely when more than 1% of successes exceed 500 ms.
- `D_op = max(100 F / A, L_ms / 500) - 1`. If all starts fail, the
  latency rate and percentile are undefined and `D_op = 99`. For two
  scored operations, `D` is the larger deviation and `K = 1` iff `D > 0`.
  If either score is missing, both trial fields are null. Retain the
  individual records and `breached_operations` for diagnosis. Exclude an
  unscored trial from model updates and discovery counts. It still costs
  one trial.
- `P = max(0, 320 - A) / 320` records the delivery shortfall. `Z = 1`
  below 304 starts. Use actual starts for a fully explained, nonempty
  window. A shortfall by itself never triggers a breach.
  `control_client_pass` requires two scores, no breach and at least 304
  starts per operation. All other lab readiness checks still apply.

## Run the tests

From the repository root in a POSIX shell, run

```sh
PYTHONPATH=apps/optimizer/src python -B -m unittest discover -s apps/optimizer/tests -p "test_client*.py" -v
```

In PowerShell, set `$env:PYTHONPATH = "apps/optimizer/src"` first, then run
`python -B -m unittest discover -s apps/optimizer/tests -p "test_client*.py" -v`.
