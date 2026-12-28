# One guarded trial

[The coordinator](../tools/guarded_trial.py) handles a single frozen
command on the dedicated Kind lab. It runs both browse and checkout.
It neither chooses the next command nor launches a campaign. Its command
line is for offline replay only. The [standalone load command](load.md)
still accepts only a zero-delay control.

## Admission and recording

The internal `run` function requires the lab context, a new run ID, the
independently retained [passing readiness digest](trial-evidence.md),
the explicit store namespace and confirmation of test writes and
restoration. For a nonzero command it also requires the reviewed
[delay preview digest](delay-plans.md). Qualify the full workload and
resources before physical use as specified in the [design](design.md#recovery).

One exclusive lock covers admission, load, possible injection, collection,
recovery and the final record. The coordinator checks outstanding attempts
and the frozen revision. It uses a new namespace, immutable configuration,
a fresh capture claim and one Job with no retries. A read-only reader on
the same node opens the claim before submission. After reader startup
the coordinator repeats admission, checks traffic, monitoring and pod
identities, and limits the final recheck to 20 seconds.

The attempt journal lives under `runs/attempts/<run_id>/`.

| Evidence | Meaning | Nonzero budget debit |
| --- | --- | --- |
| Preparation stopped before submission | No Job request was sent | 0 |
| Submission intent or Job UID alone | Load start remains unknown | Unresolved |
| First verified k6 start | The load started | 1 |
| Later failure, missing stream or interrupted cleanup | A witnessed start still counts | 1 total |

Controls always spend zero units. Count by run ID once across all receipts.
The normalized [intervention cost](delay-space.md) is a separate value.
The reader inspects complete lines in the first 64 KiB of the event file.
It checks setup, manifest, generator pod UID and the first request start.
A running container alone cannot confirm load. The exported first start
must match the live event. If the remaining scheduled time cannot cover
50 seconds, the coordinator stops before injection.

## Observation and recovery

For a control, retain the setup plus 15-second anchor and require absence
of chaos resources. For a fault, check the same live k6 pod and all
11 targets during the [delay session](delay-session.md). Reject competing
load and unrelated chaos. Sample both requested rules together. The
first joint confirmation sets the anchor after clock uncertainty. The
session attempts conditional cleanup in its `finally` block even when
the generator disappears or the journal fails. Cleanup uncertainty
blocks progress.

Both operations use the [same client window](client-capture.md) from
anchor plus 5 seconds inclusive to plus 45 seconds exclusive. Require
coverage through plus 50 seconds. The 60-second Prometheus diagnostic
range ends at this last deadline. Its samples do not determine the
client score. Retain the full raw files, even for an unscored stream.
Missing observations must never be converted into successful requests.

After generator completion, export and verify the client archive before
restoring the store. [Replay](../tools/trial_exposure.py) checks the
hashes of the delay journal, generator identity, joint observations,
per-pod rules and removal record. The [recovery guard](cooldown.md)
reconciles transactions, restores the fixture and checks stability.
It consumes the final check to record recovery. A later invocation must
obtain its own admission.

A successful write of `result.json` records the run ID, budget debit,
command ID, normalized cost `C`, breach label `K`, deviation `D`,
control status, archive digest and review flag. A valid fault breach
is an observation. A failed control, unscored trial or monitoring problem
requires review. An exception leaves a blocked or incomplete attempt.
Preserve all directories, the Job and claim. Inspect missing receipts
and actual resources before any authorized recovery. Never retry a Job
or infer a refund from a missing file.

## Verification

Run the offline integration tests from the repository root.

```sh
python3 -B -m unittest discover -s tests -p test_guarded_trial.py -v
```

For replay retain the original revision, the two independent digests and
the corresponding `runs/trials`, `runs/load` and, for faults, `runs/delays`
directories. Keep `runs/attempts` and `runs/cooldown` for the separate
budget and recovery audit.

```sh
python3 -B tools/guarded_trial.py "$RUN_ID" --readiness "$READINESS_SHA256" --archive "$ARCHIVE_SHA256"
```

Replay verifies the archive and recomputes the client score. It cannot
establish physical recovery. The tests simulate Kubernetes, k6 files,
Prometheus and database maintenance. Real reader startup, event flush
latency, polling overhead and concurrent volume access still need
verification on the target machine.
