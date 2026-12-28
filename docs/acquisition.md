# Which delay command should be tried next?

The [ranking function](../apps/optimizer/src/fault_discovery/acquisition.py)
takes usable observations and [Gaussian process forecasts](gaussian-process.md)
for the remaining commands. It returns an ordered list of eligible commands,
the winning forecast, the number tied for first, the phase and the lowest
observed breach cost. It does not execute a trial.

A breach requires a measured two-route deviation $D>0$. A zero deviation
leaves the threshold intact. Let $b$ be the lowest [cost](delay-space.md)
among observed breaches and $p(x)=\Phi(z(x))$ the predicted probability of
a breach in the next usable trial at command $x$.

## Apply the first matching rule

| Phase | Condition | Eligible commands | Maximize |
| --- | --- | --- | --- |
| `first` | No observed breach | All remaining | $p(x)$ |
| `cap` | $b>C^*$ and a command within the cap remains | $C(x)\le C^*$ | $p(x)$ |
| `improve` | A cheaper command remains | $C(x)<b$ | $p(x)(b-C(x))$ |
| `coverage` | Otherwise | All remaining | Latent variance |

The cap is the cost of a single 1,500 ms delay. The full registry fixes
the cost scale even when a search uses only four targets. Filtering a
display after ranking cannot change eligibility. Restricting the search
pool itself can remove candidates and change the phase.

For example, after a breach at two 800 ms delays, the policy first seeks
a breach within the cap. A breach at a single 1,500 ms delay meets that
goal exactly. The next step then looks for a strictly cheaper breach.

In `improve`, a breach lowers the incumbent cost by a known amount.
A healthy outcome yields zero improvement. Their probability-weighted
average is the expected one-step cost reduction conditional on a usable
trial. This utility does not reward larger deviations. Once no cheaper
command remains, coverage favors uncertainty about the underlying
response. Extra measurement noise alone cannot raise that score.

## Reproduce the ordering

Pass one forecast per remaining command in a fixed tie order. The caller
must remove every attempted command, including attempts with unusable
measurements. It also owns initialization, the trial budget and the
decision to stop when the pool is empty. The ranker checks the ordered
space, duplicate commands and overlap with usable observations.

The raw score is $z$ in the first two phases, $\log\Phi(z)+\log(b-C(x))$
in `improve` and latent variance in `coverage`. Monotone transformations
retain distinctions when a reported probability rounds to zero or one.
The log CDF is evaluated directly. Scores are comparable within a phase.

Only the sort key is rounded to 12 decimal places with NumPy. A stable
descending sort keeps the supplied order within ties. The result retains
the original score and forecast for each eligible command. Cap membership
uses the exact integer test and cost improvements use unrounded costs.

Run the [policy tests](../apps/optimizer/tests/test_acquisition.py) from
the repository root with the [optimizer dependencies](gaussian-process.md)
installed.

```sh
PYTHONPATH=apps/optimizer/src python -m unittest discover -s apps/optimizer/tests -p test_acquisition.py
```

These checks use synthetic observations. They cover the decision rules
and numerical edge cases. They cannot establish how many physical trials
the policy will need to find a breach.
