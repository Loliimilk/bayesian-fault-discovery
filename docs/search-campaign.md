# A search between two load controls

The [campaign coordinator](../tools/search_campaign.py) runs an opening
control, up to $B$ distinct fault attempts and a closing control. A single
exclusive lab lock covers the whole series. Each step still needs fresh
readiness, client evidence, cleanup and recovery. No second search or
single trial can acquire the same lock in between.
The [comparison launcher](comparisons.md) holds this lock across the
entire schedule and starts each search with an empty history.

The [Kind launcher](optimizer-job.md) runs each calculation in a separate
Job and checks its export against the host before admitting a trial.
The offline tests simulate the lab. Physical use requires the full-stack
[qualification checks](design.md#recovery), explicit store opt-in and
confirmation of the test writes and restoration. For every fault the
caller must supply a reviewer that returns the digest of the independently
approved [delay preview](delay-plans.md). A missing or different digest
stops execution before load. The trial coordinator reconstructs the plan
against the live inventory before using it.

## Admission

Each control uses the zero vector and the same two streams as a fault.
Check browse and checkout separately in the common 40-second window.
Each needs a usable score, no SLO breach and at least 304 of the nominal
320 starts. Exactly 304 passes the volume check. Spare starts on one
route cannot compensate for a shortfall on the other.

| Event | Budget effect | Next action |
| --- | --- | --- |
| Opening control fails | None | Stop before any fault |
| Confirmed fault with recovery and a usable observation | One | Update the [search](search.md) and continue, even after a breach |
| Confirmed fault with missing evidence or a review flag | One | Preserve the attempt, exclude it from training and stop for review |
| Failure before submission | None | Stop and inspect the journal |
| Submission with no reliable start evidence | Unresolved for a fault | Stop without a retry or a refund |
| Interruption after a confirmed fault start | One total | Reconcile the original run ID before any further work |
| Closing control fails | None | Preserve descriptive outcomes and exclude the series from comparison |

The fault budget counts attempts, not the normalized cost of the delay.
A control always costs zero budget units. A shortfall in fault traffic
is a diagnostic and does not by itself invalidate the client score.
The first breach does not stop the search. No closing Job is submitted
after a safety stop, even if the remaining budget is zero.

## Journal

A new directory under `runs/searches/<search_id>/` contains the following
records. Files use the [trial evidence](trial-evidence.md) writer, which
flushes the bytes and publishes each file without replacing an earlier one.

| File | Written when |
| --- | --- |
| `search.json` | Before the opening control. Records the revision, namespace UID, graph reference, registry, selection, policy, seed, order, package versions, applicable GP parameters and budget. Comparison entries link to the schedule and block. |
| `first-model.json` | Before the first model-guided attempt, if reached. Contains the initial forecasts and complete frozen ordering. |
| `NNNN-role/optimizer/` | With the Kind launcher, contains the request, resource UIDs, response and verification receipt before admission. |
| `NNNN-role/decision.json` | Before admission. Binds the run ID and vector to the role, spent budget and decision, including reference choices when available. |
| `NNNN-role/preview.json` | Before review of a nonzero delay. |
| `NNNN-role/admission.json` | After readiness and any required review, before handing off to the guarded trial. |
| `NNNN-role/receipt.json` | Immediately after the guarded trial returns, before replay. |
| `NNNN-role/outcome.json` | After replay and identity checks. Includes both operation scores and telemetry issues. |
| `summary.json` | At completion or a recorded review stop. Includes control status, charged attempts, usable responses, breach count and comparison eligibility. |
| `interrupted.json` | On a caught interruption, when storage permits. Includes the pending step, start evidence and confirmed spend. Total spend is null for an unresolved fault start. |

A campaign can be eligible for comparison only after two passing controls,
the full budget and usable fault data. Eligibility says nothing about
statistical power or which search method performs better.

Keep the [single-trial records](guarded-trial.md) with the search.
The per-run archive remains the source of the raw measurements. Preserve
the original directories even if a process or disk failure prevented a
final journal entry. An incomplete search or unresolved trial blocks a new
campaign. Review the external records and lab state before any recovery.
Reading a decision does not authorize another submission.

## Offline verification

Use the [optimizer environment](gaussian-process.md#run-the-tests) from
the repository root. The [campaign tests](../apps/optimizer/tests/test_campaign.py)
write temporary files and simulate the cluster and guarded trial returns.

```sh
python -B -m unittest discover -s apps/optimizer/tests -p test_campaign.py -v
```

These tests verify sequencing, persistence, budget accounting and stop
conditions. They do not measure throughput or recovery on a physical lab.
