# Collect store telemetry in Kind

Use a dedicated [Kind lab](kind.md) with the [store](kind-store.md) built
from the same clean Git revision. Use the same Linux account and Docker
context throughout. An earlier build may lack SQL gauges. Keep the store
idle during acceptance. No command here places an order or injects a fault.

## Inspect offline

```sh
python3 -B tools/kind_telemetry.py plan
python3 -B tests/test_telemetry.py -v
```

The preview has a placeholder namespace UID, node address and certificate.
Do not apply it. The [renderer](../tools/prometheus_config.py) pins
[Prometheus v3.13.7](https://hub.docker.com/r/prom/prometheus/tags?name=v3.13.7)
by image index digest. It writes JSON, a YAML subset, into an immutable
ConfigMap. The collector runs as a single non-root Pod in `bfd-monitoring`.
The store namespace retains exactly 11 targets. No additional Service,
Ingress or host port is created.

## Install and verify

```sh
python3 -B tools/kind_store.py status --context default
python3 -B tools/kind_telemetry.py install --context default
```

Installation requires image registry access from the node and room for
the collector. It creates a namespace, a service account, two roles and
their bindings, a ConfigMap and a Pod. The installer uses create only.
An existing namespace or a conflicting object stops installation. Inspect
partial resources before retrying. Cluster-scoped roles and bindings can
outlive their namespace. Keep the lab dedicated to this project.

- Pod discovery can list and watch pods in `bfd-store`. It selects the
  lab UID, HTTP component, running phase and management port 9090.
  Unready services remain observable. Application requests carry no
  Kubernetes authorization header. A PostgreSQL pod has no HTTP target.
- The collector can read `nodes/metrics` on `bfd-lab-control-plane`.
  [Kubelet authorization](https://kubernetes.io/docs/reference/access-authn-authz/kubelet-authn-authz/)
  applies to the node. It can expose metrics for other namespaces to the
  collector. A metric filter keeps only the two store pod metrics.
  No Secret access, exec or node proxy permission is granted.
- The installer reads the public serving certificate at
  `/var/lib/kubelet/pki/kubelet.crt` from the verified Kind container.
  HTTPS uses that certificate and the node DNS name with no redirects.
  This requires the default self-signed Kind certificate with a matching
  DNS name, an internal IPv4 address and kubelet token authentication.
  If these differ or the certificate rotates, stop and inspect the lab.
  Keep TLS verification enabled.

Installation includes the coverage check. Repeat that check independently
with the following command.

```sh
python3 -B tools/kind_telemetry.py verify --context default
```

Prometheus listens on pod loopback. The checker opens a temporary
loopback-only port forward and closes it on exit. Allow 20 seconds for
discovery, 60 seconds for the sample window and another 5 seconds for
in-flight scrapes. Image download and startup are additional. Every
verification uses a new window. The collector stays running. It requests
100m CPU and 128 MiB memory with limits of 500m and 512 MiB. A 1 GiB
`emptyDir` holds the TSDB with six-hour and 512 MiB retention settings.
WAL and head overhead can exceed the retention target. Replacing the
collector pod discards its local data.

## Read the evidence

Each run creates an ignored `runs/telemetry-*` directory. Keep the run
metadata, configuration, target and collector identities, raw samples,
coverage report and operation queries together. Only `success.json`
marks a passed check. An incomplete report lists failures by target and
metric. A failed query or an unavailable pod can stop the run earlier.

Both jobs scrape every five seconds with a four-second timeout. The
[checker](../tools/telemetry.py) uses a single Prometheus evaluation time
and a [raw range vector](https://prometheus.io/docs/prometheus/latest/querying/basics/#range-vector-selectors)
over the preceding minute, excluding the left endpoint. A stepped
instant query could return one old value several times.

| Source | Reading | Unit | Acceptance |
|---|---|---|---|
| Prometheus | `up` for six services and one kubelet | 0 or 1 | At least 12 samples per target, all 1 |
| Service management port | Service identity, process CPU, current RSS | 1, CPU seconds, bytes | Same timestamps as the service scrapes |
| Five backend readiness handlers | Latest SQL result and age | 0 or 1, seconds | All 1 and at most 10 seconds old on every scrape |
| Kubelet `/metrics/resource` | `pod_cpu_usage_seconds_total` | CPU seconds | Per pod, cumulative, no reset |
| Kubelet `/metrics/resource` | `pod_memory_working_set_bytes` | bytes | Per pod, positive working set |

Expect 57 diagnostic series. Scrape gaps including the window edges may
reach six seconds to allow one second of jitter. The kubelet publishes
[resource samples](https://kubernetes.io/docs/reference/instrumentation/metrics/)
on its own clock. Preserve its timestamps. Require at least three distinct
samples per pod and metric with no gap over 20 seconds, including the
window edges. This local freshness rule permits a slower source cadence.
It does not guarantee five-second CPU resolution. Missing data, duplicate
series, nonfinite values, changed identities or restarts fail the check.
Pod resource metrics use namespace and pod name. The surrounding inventory
checks bind those names to stable UIDs. Keep process RSS separate from
pod working set. Read CPU as a counter and use its rate for average cores.

## Query traffic

The three saved queries use the same end time. The first two report
requests or dependency attempts per second by operation and outcome.
The third estimates the 99th percentile of handler latency in seconds.

```promql
sum by (service, operation, outcome) (rate(store_http_requests_total{job="store"}[1m]))
sum by (service, operation, protocol, target, outcome) (rate(store_dependency_requests_total{job="store"}[1m]))
histogram_quantile(0.99, sum by (service, operation, le) (rate(store_http_request_duration_seconds_bucket{job="store"}[1m])))
```

Idle targets can have empty traffic results or undefined quantiles.
A new counter needs multiple samples for a rate. SQL counts represent
[database scopes](metrics.md), and a passing readiness query checks only
the application login and migration marker. These diagnostics cannot
establish client success, recovery under load or the experimental score.
