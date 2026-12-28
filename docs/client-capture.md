# Verify one client capture

The [capture reader](../apps/optimizer/src/fault_discovery/client_capture.py)
checks the three [k6 outputs](load.md) and passes the two classified cohorts
to the [client scorer](client-scoring.md). The reader is offline. It cannot
establish cluster identity, fault exposure or clock agreement on its own.

For a complete control archive, use the [offline verifier](control-evidence.md)
to reconstruct the observation interval from recorded samples.

## Replay a capture

Use the verified manifest, the Pod UID from a separate Job record and
the controller's continuous coverage interval on the client clock.
Keep one capture per directory. The following example assumes the package
is on the Python path and the manifest and coverage have already been
verified by the caller.

```python
from pathlib import Path
from fault_discovery.client_capture import VerifiedSpan, evaluate_capture


def replay(directory, plan, pod_uid, mode, first_ms, through_ms):
    root = Path(directory)
    span = VerifiedSpan(first_ms, through_ms, fault=mode == "fault")
    with (root / f"{pod_uid}.events.jsonl").open(encoding="utf-8") as events, \
         (root / f"{pod_uid}.metrics.jsonl").open(encoding="utf-8") as metrics:
        return evaluate_capture(
            run_id=plan["run_id"], capture_id=pod_uid,
            manifest_sha256=plan["manifest_sha256"], mode=mode, span=span,
            events=events, metrics=metrics,
            summary=(root / f"{pod_uid}.summary.json").read_text(encoding="utf-8"),
        )
```

All times are Unix milliseconds. If coverage cannot be verified, pass
`span=None` to the reader. A missing file prevents replay. Preserve the
failed attempt. Never derive controller coverage from the k6 files alone.

## One window, two schedules

For a control, the anchor is setup plus 15 seconds. For a fault, it is the
first controller observation of all requested injections active together.
Separate observations of individual faults do not establish this time.
Both operations use starts in `[anchor + 5 s, anchor + 45 s)`. Require
continuous coverage through `anchor + 50 s` to allow the last request to
finish. Each scenario must cover this interval on its own clock.

Every stream has 720 scheduled slots, spaced 125 ms apart from its own
origin. Reconcile all 90 seconds, including warmup and drain. Sort observed
starts and timestamped dropped iterations together. For each slot, the
absolute difference from its scheduled time must be strictly less than
62.5 ms. This keeps the slot assignment unambiguous. A dispatch suppressed
at the right boundary is recorded separately and sends no request.

Use actual start times to select requests. A start scheduled just before
the left edge but observed inside moves in. A start scheduled inside and
observed at the right edge moves out. The same accounting applies to
drops. Verify the following identity for each stream.

```text
starts in window + drops in window = 320 + moved in - moved out
```

An explained drop has no HTTP outcome. A missing start without a matching
drop or boundary crossing leaves that stream unscored. The scorer uses
actual starts and reports the shortfall separately. The [profile count
check](load.md#inspect-the-three-outputs) still requires full delivery.

## Evidence and outcomes

- Verify one setup, one teardown, the manifest digest and both UUIDs.
  Match events by operation and iteration within the capture. Iteration
  zero can occur in both streams. Check the VU, origin and elapsed time.
  The fixed profile reserves 48 VUs per stream in one 96-VU process.
- Reconcile scenario counters against the summary. Raw HTTP points carry
  no iteration ID. Match each point once by operation, status, error code
  and a compatible request interval. This checks consistency. Overlapping
  identical requests can admit more than one matching.
- Use client elapsed time, including connection setup. Browse expects
  HTTP 200 and Checkout expects 201. An unexpected status, a recognized
  network failure or an elapsed time over 5,000 ms counts once. A late
  database write cannot turn a timeout into a successful response.
- The [k6 error codes](https://grafana.com/docs/k6/latest/javascript-api/error-codes/)
  distinguish request and dial timeouts from generic errors. The reader
  accepts only the transport codes listed in the module with a matching
  error flag. An invalid URL or an ambiguous client exception blocks
  scoring. Never infer a timeout from a missing terminal.
- Shared evidence errors block both scores. A local inconsistency retains
  the other operation's diagnostics. Either case withholds the trial label
  and deviation. A positive or negative score describes one observed
  window. A client result alone cannot admit a physical experiment.

## Offline tests

From the repository root in a POSIX shell, run

```sh
PYTHONPATH=apps/optimizer/src python -B -m unittest discover -s apps/optimizer/tests -p "test_client*.py" -v
```

The [fixtures](../apps/optimizer/tests/test_client_capture.py) generate
both JSONL streams and the summary in memory. They require no running
store, controller or k6 process.
