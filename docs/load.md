# Run a no-fault k6 control

One Job runs two independent [arrival schedules](https://grafana.com/docs/k6/latest/using-k6/scenarios/executors/constant-arrival-rate/).
Each iteration sends one request to Gateway without redirects or application retries.

| Stream | Request | Expected | Starts |
|---|---|---:|---:|
| Browse | GET the Seattle catalog | 200 | 8/s for 90 s |
| Checkout | POST one Summit X order for Seattle | 201 | 8/s for 90 s |

Checkout uses the frozen request in the [manifest](../contracts/run.schema.json).
It requires no successful catalog call. The idempotency key combines the
run UUID, operation and [scenario iteration](https://grafana.com/docs/k6/latest/javascript-api/k6-execution/).
The local fixture port is for loopback testing only. The Job uses the store service.

With a five-second timeout, 8 starts/s can occupy 40 virtual users per stream.
The generator [preallocates](https://grafana.com/docs/k6/latest/using-k6/scenarios/concepts/arrival-rate-vu-allocation/)
48 per stream and allows ten seconds for pending requests to finish.
Both schedules share one process and node. Verify capacity on the intended
cluster before using this profile for measurements.

## Preview without traffic

Create a zero-delay [trial record](trial-evidence.md) and set `RUN_ID` to
its UUID. Previewing reads the archived inputs and prints a suspended Job.
Do not apply the preview directly.

```sh
python3 -B tools/kind_load.py plan "$RUN_ID"
```

## Reproduce the timeout check locally

Use k6 2.4.0 and an empty scratch directory outside the trial record.
Copy the verified `run.json` and `inputs/load/store.js` into it as siblings.
Use a concurrent HTTP fixture bound to `127.0.0.1` on an unused port.
For one route, hold connections open until the client disconnects. Reply
immediately on the other route with the expected status. Record requests
and order keys. From the scratch directory, set `PORT` to the fixture port
and run the following command on Linux.

```sh
CAPTURE_ID=$(python3 -c 'import uuid; print(uuid.uuid4())')
k6 run --quiet --no-usage-report --address= --log-format=raw \
  --console-output="$CAPTURE_ID.events.jsonl" --out="json=$CAPTURE_ID.metrics.jsonl" \
  -e CAPTURE_ID="$CAPTURE_ID" -e FIXTURE_PORT="$PORT" store.js
```

Repeat with a fresh control and reverse the slow route. Keep failed attempts.
Check for 720 timeouts on the slow route, 720 expected statuses on the
other and 720 distinct order keys in each capture. Run the accounting
check below with the scratch paths. Never submit fixture runs to the lab.

## Submit only to the dedicated lab

**This can create 720 test orders.** Prepare the initial database state,
record a passing readiness check and ensure the lab has a working
`standard` storage class. Replace `default` with the active Docker context.
Keep the checkout and lab exclusively available to this run.

```sh
python3 -B tools/kind_load.py submit "$RUN_ID" --context default --confirm create-test-orders
```

Submission checks the source, repeats readiness and rechecks the archive.
It records intent under `runs/load/<run_id>/` before creating a namespace
named `bfd-load-<run_id>`, an immutable ConfigMap, a 256 MiB claim and
the Job. The command returns after creation. Inspect the Job and its Pods
separately. The Job has no retries and a 240-second deadline. Kubernetes
can still start a replacement Pod. Reject multiple executions.

If creation fails or the response is lost, inspect the recorded identities
and live resources. Preserve partial output. Never resubmit the same ID.
No automatic deletion or export runs here. Retain the namespace and claim
until the files have been copied and verified. Restore the initial data
before another control.

## Inspect the three outputs

The Pod UID identifies the capture. The claim holds files in its root.

| Suffix | Contents |
|---|---|
| `.events.jsonl` | Setup, starts, terminal outcomes including errors, suppressed callbacks and teardown |
| `.metrics.jsonl` | Raw k6 samples with run and capture tags |
| `.summary.json` | Counts for each stream and the manifest digest |

After copying all three files into one directory, use the matching manifest.

```sh
python3 -B tools/check_load.py "runs/trials/$RUN_ID/run.json" "$CAPTURE_ID.summary.json"
```

The checker reconciles each stream's events, counters and summary. Require
720 paired requests per stream and zero dropped iterations. A callback at
the end of the schedule can increment `iterations` without sending HTTP.
The script records it separately as `boundary`. An exit code of zero from
k6 alone does not establish completeness.

Inspect starts before, during and after the [control window](design.md)
from 20 s inclusive to 60 s exclusive after setup. Expect 320 per stream
inside the window. The drain count includes terminals at or after the
90-second stream boundary. Counts alone cannot establish exact spacing,
clock accuracy, request success, service recovery or trial validity.
For slot reconciliation and outcome classification, see the
[client capture checks](client-capture.md).
