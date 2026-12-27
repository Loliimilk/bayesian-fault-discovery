# Verify a control archive

This workflow covers the [zero-delay Job](load.md). It requires a clean
checkout, a passing [readiness record](trial-evidence.md), the dedicated
single-node lab and a terminal that remains open until export finishes.
The existing submission confirmation authorizes up to 720 test orders.
Do not start a second generator or change the store during collection.

## Replay without a cluster

Save the printed `archive_sha256` separately from the archive. From the
same source revision, set `RUN_ID` and `ARCHIVE_SHA256` to the recorded
values and run

```sh
python3 -B tools/kind_load.py verify "$RUN_ID" --expect "$ARCHIVE_SHA256"
```

Replay checks the trial record, the approved script and resource hashes,
the run and Pod identities, the submission receipts and the individual
files. It derives the observation span again and computes both operation
scores and their maximum from the raw client files. The recomputed result
must match the saved score byte for byte. The digest is useful only with
a trusted external copy. It does not authenticate the original observer.

| Exit | Meaning |
|---|---|
| 0 | Archive verification passed and the recorded client, monitoring and journal checks passed. |
| 1 | No verified result. Preserve the Job, claim, partial files and receipts for inspection. |
| 2 | Archive verification passed but the control failed at least one check. Retain the reasons and measurements. |

None of these exits restores the initial data or confirms recovery for a
subsequent experiment. Never resubmit the same ID.

## Evidence collected during submission

The [observer](../tools/load_observer.py) keeps the lab lock and samples
the control every five seconds. It checks the immutable ConfigMap against
the archived script and manifest. Each poll checks the generator owner,
Pod UID, node, container identity, arguments, mounts and restart count.
It checks all 11 target identities, looks for other active k6 pods across
namespaces and checks for Chaos Mesh resources. It rejects a replacement
generator. Unlabeled external traffic and changes between polls can escape
detection. Keep the lab exclusive.

The [context check](../apps/optimizer/src/fault_discovery/client_context.py)
compares the controller wall clock to monotonic elapsed time and brackets
a Kind node clock reading within each poll. The elapsed clock difference
may be at most 5 ms, a poll may take at most 4 s and the time from the
start of one poll through the end of the next may be at most 9 s. The
node clock bound may be at most 5 s. The first poll's upper bound and
the last poll's lower bound shrink the usable span. Missing coverage
through the final client deadline withholds the score. The observer
records sampled evidence and cannot establish uninterrupted exposure.

## Files and interpretation

Keep both `runs/trials/<run_id>/` and `runs/load/<run_id>/`. The latter
contains the following evidence.

| Files | Contents |
|---|---|
| `intent.json`, resource receipts, `reader.json` | Readiness digest, submitted resource digest and Kubernetes identities |
| `initial.json`, `sample-*.json`, `context.json` | Preflight state, poll times, target UIDs, storage bindings, runtime identities, final target snapshot and configured dependencies |
| Pod UID followed by `.events.jsonl`, `.metrics.jsonl`, `.summary.json` | Three raw k6 files copied from the bound claim |
| `score.json` | [Client verdicts](client-scoring.md), diagnostic counts and any invalidity reasons |
| `metrics.json` | Raw resource series, coverage checks, traffic summaries, raw route counters and monitoring problems |
| `journals.json` | Read-only Order and Payment comparison after the Job finishes |
| `archive.json` | SHA-256 digests of the evidence files and source scripts, plus the run, capture and readiness identifiers |

Prometheus queries cover the 60 seconds ending at setup plus 65 seconds.
This includes the entire client window and the final five seconds allowed
for completions. Preserve [native resource timestamps](telemetry.md).
A missing sample or an unavailable query can block the control while a
valid client result remains available. Server histograms cannot replace
a missing client outcome.

Use [graph verification](dependency-graph.md) to compare the endpoint
bindings in `context.json` with counter increases in `metrics.json`.
This separate offline step preserves the client verdict even when a
dependency cannot be confirmed.

The [journal audit](reconciliation.md) compares counts and matching
digests across two reads. Verification also compares the full run's
successful client checkouts with confirmed orders. A late commit can
increase the server count. A timeout remains a client failure. This
aggregate check cannot attribute a late write to a particular timeout.

## Retention and interruption

After successful Job completion the [exporter](../tools/load_export.py)
creates one unprivileged reader Pod using the pinned Python image. It mounts
the claim read-only, accepts files up to 64 MiB each and checks each SHA-256
on transfer and after local readback. The reader stops on its own. No command
here deletes a Job, Pod, volume or namespace.

An interruption can leave an incomplete archive. Keep the original claim
and all local files. A digest mismatch or missing receipt blocks verification.
Inspect the cause before any manual cleanup. A verified archive is a record
of the attempt, including an unfavorable or unscored result.
