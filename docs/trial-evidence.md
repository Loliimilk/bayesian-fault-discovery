# Record trial inputs and readiness

Use a clean checkout and a local filesystem that supports hard links.
The [recorder](../tools/record_run.py) creates a private directory under
`runs/trials/<run_id>/`, ignored by Git. It works offline for planning and
verification. Only `ready` contacts an existing lab. None of these commands
starts a workload or injects a fault.

## Prepare a run

For a control, leave all eleven delays at zero.

```sh
python3 -B tools/record_run.py init --seed 42
```

For a planned 150 ms delay at Payment, set coordinate 5, counting from zero.

```sh
python3 -B tools/record_run.py init --seed 42 --delays-ms 0 0 0 0 0 150 0 0 0 0 0
```

Each command returns a different UUIDv4. Keep the printed `run_id` and
`head_sha256` in a separate log. The seed is a user-supplied unsigned
32-bit integer. It never determines the run ID. The [schema](../contracts/run.schema.json)
accepts zero, one or two active targets on the [delay grid](design.md).
The position in `target_order` identifies the delay in `delays_ms`.
Preserve every zero, even when a search considers only a subset of targets.

| Record | Contents |
|---|---|
| `run.json` | Schema version, ID, UTC creation time, seed, Git commit and tree, clean status, recorder Python version, pinned versions, targets, streams, graph and digests |
| `inputs/` | Exact approved bytes under their repository-relative names |
| `readiness.json` | Optional one-time decision with run ID, manifest digest, UTC start and finish, result and stage digest |

The two stream IDs are `browse` and `checkout`. Each stream records the
method, path, request body, expected status, planned rate and duration,
timeout, redirect and retry limits. Both plan 720 starts. These are
scenario specifications. No k6 script or measured start count is implied.
The graph is the frozen **reference** fixture. An observed graph needs a
separate comparison with configuration and control traffic. The configured
tool and image versions are pins, independent of runtime identities.

## Verify and record admission

Replace the example ID and digest with values returned by the recorder.
Use the active Docker context for the [readiness check](readiness.md).

```sh
python3 -B tools/record_run.py verify "$RUN_ID" --expect "$HEAD_SHA256"
python3 -B tools/record_run.py ready "$RUN_ID" --context default
python3 -B tools/record_run.py verify "$RUN_ID"
```

The optional `--expect` compares the latest digest with a separately
retained value. Keep the new digest after a stage is recorded. Verification
checks file integrity. Read the separate `readiness_passed` field before
interpreting the result. It is `null` without a decision, `false` on a
recorded failure and `true` after a successful check. A valid failure
record passes integrity verification. The `ready` command itself exits
with an error on failure. A recorded pass describes that check only.

A mismatched checkout or invalid archive blocks admission. A check that
runs and fails records a failed decision when storage is available.
Use a new run after correcting a failed check. The recorder refuses to
replace an existing run or decision. Keep other client activity stopped.

## Reproduce the hashes

Schema version 2 pins 15 reviewed files, including the [k6 script](../load/store.js), target and HTTP
contracts, graph, design, seed data, dependency lock, image definitions
and platform configuration. No directory scan supplies input names.
Missing, linked or changed inputs fail creation. The recorder never
copies the working environment, private kubeconfig, database credentials
or arbitrary logs. Retain the source revision to recover the full code.

File digests cover exact bytes. For structured digests use SHA-256 of
UTF-8 JSON with sorted object keys, compact separators, ASCII escaping
and one final LF. Array order matters.

- Each stream hash covers its object without `sha256`.
- The scenario hash covers `profile`, `target_order`, `delays_ms`, `streams`,
  `graph`, `generator` and `snapshot_sha256`. Repeating a scenario with a different
  seed or UUID preserves this hash.
- The manifest hash covers all other manifest fields. The readiness
  record includes that hash and covers all its own fields except
  `stage_sha256`. The current head is the stage digest if present,
  otherwise the manifest digest.

Version 2 records the k6 image and generator settings for a [load control](load.md).
Keep version 1 records unchanged and verify them with the original recorder
and schema from their recorded revision. Schema validation
alone cannot recompute the hashes. Review the allowlist and update its
digests whenever an approved input changes. Changing the meaning or order
of targets requires a new profile.

## Interrupted writes

The recorder reserves a new directory exclusively, writes and flushes
each temporary file, then publishes it with a same-directory hard link
that fails if the name already exists. It publishes the manifest last.
A directory without a complete manifest is incomplete. Keep it for
diagnosis and allocate a new run. An interrupted readiness write leaves
the manifest intact. A missing decision gives no permission to proceed.

This is write-once behavior in the recorder. A user with filesystem
access can still modify or remove files. A separate trusted head digest
is necessary to detect a rollback. Atomic publication does not guarantee
survival of disk failure or sudden power loss.

```sh
python3 -B tests/test_record_run.py -v
```
