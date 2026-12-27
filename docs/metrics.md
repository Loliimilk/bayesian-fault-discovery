# Store metrics

Each HTTP service exposes `GET /metrics` on its internal management
listener, port 9090, in the [Prometheus text format](https://prometheus.io/docs/instrumenting/exposition_formats/).
Gateway does not forward that path on port 8080. No extra host port or
collector is required to run the application. See the [Prometheus guide](telemetry.md)
for collection and pod monitoring in Kind.

## Measurements

| Metric | Type | Meaning |
|---|---|---|
| `store_service_info` | Gauge | One per running service process |
| `store_sql_ready` | Gauge | Latest completed backend SQL readiness check, 1 for success or 0 for failure |
| `store_sql_ready_age_seconds` | Gauge | Monotonic time since that check, in seconds |
| `store_http_requests_total` | Counter | Requests handled on the business listener |
| `store_http_request_duration_seconds` | Histogram | Time from GET or POST handler entry through response write |
| `store_dependency_requests_total` | Counter | Outgoing HTTP attempts and application database scopes |
| `store_dependency_request_duration_seconds` | Histogram | Elapsed time per outgoing attempt or database scope |
| `store_process_cpu_seconds_total` | Counter | Cumulative user and system CPU time for this process |
| `store_process_resident_memory_bytes` | Gauge | Current Linux process RSS, omitted if unavailable |

The five backends use their existing `/readyz` check to query migration
version 2 with the application login. Both gauges carry `service` and
`database`. They are absent before the first check and always absent
on Gateway. Scraping the metrics never opens an extra connection to SQL.

Counters and histograms start over on process restart. A traffic series
appears on its first observation. Absence of a series cannot distinguish
an unused dependency from a missing scrape. Keep the target identity and
scrape health when interpreting changes.

Process metrics carry the `service` label. Request metrics also carry
`operation` and `outcome`. Dependency metrics add `protocol` (`http` or
`sql`), `target` and `route`. The caller's operation stays attached to its outgoing
calls. For example, an Order checkout records calls to `inventory`,
`pricing`, `payment` and `order-db` under `operation="checkout"`.

Gateway derives `route` from the public operation and ignores any client
`X-Store-Route` value. Internal requests propagate `browse` or `checkout`
in that header. Missing, duplicate or unrecognized values at a downstream
service become `other`. For example, Inventory can record `availability`
on either route. This lets the [graph check](dependency-graph.md)
separate their SQL activity. The header is diagnostic and grants no access.

Operations come from a fixed method and path table. Values include
`browse`, `checkout`, `availability`, `prices`, `quote`, `authorize`,
`lookup`, `cities`, `stores`, `storefront` and `unmatched`. The exporter
does not use raw URLs, query strings, keys, payloads, SQL, passwords,
exception messages or order identifiers as labels.

## Reading an outcome

- Incoming GET and POST handlers record the response status or
  `write_error` for a detected connection interruption. A successful write
  does not prove that the client received or accepted the response.
  Requests rejected before dispatch by the HTTP server are outside this scope.
- Outgoing HTTP records one call through response decoding. A valid
  upstream 504 is distinct from a local `timeout`. Other transport or
  decoding failures use `error`. Later business validation can still
  reject a decoded response.
- SQL records one `application_db` scope, including connection setup,
  queries and context exit. An application exception can abort a scope
  (`aborted`). Driver cancellations use `canceled`, other failures use
  `error`, and a normal exit uses `ok`. A scope may contain several SQL
  statements. A fresh Order checkout normally uses three scopes against
  the same database.
- Only a business handler establishes a caller for outgoing metrics.
  Management requests, readiness queries, initialization and standalone
  maintenance do not contribute traffic or dependency observations.

The histograms use a monotonic clock and cumulative upper bounds of 5,
10, 25, 50, 100, 150, 250, 400, 500, 800, 1000, 1500, 2000, 5000 and
10000 ms, followed by `+Inf`. Exported bounds and sums are in seconds.
The 500 ms bucket includes exactly 500 ms. For each label set the
`+Inf` bucket, histogram count and request counter agree in one scrape.

## Check the two paths

```sh
python -B tests/test_store_metrics.py -v
```

The offline check starts six loopback HTTP handlers with synthetic SQL
responses. It compares observed calls with the [reference graph](../tests/fixtures/store-11-v1.graph.json).

| Operation | Incoming handlers, including Gateway | Outgoing HTTP calls | Database scopes |
|---|---:|---:|---:|
| Seattle listing | 4 | 3 | 3 |
| Fresh checkout | 5 | 4 | 6 |

Together these requests exercise seven HTTP edges and five distinct SQL
edges. Count each `(service, target, protocol)` once when describing the
graph. Repeated calls on the same edge still contribute to its volume.
A second listing must increment existing counters without adding labels.

The test shares one process across roles. Its CPU and RSS readings cannot
be attributed to individual services. In deployment each metric covers
the Python process, including its management work. Container, pod, node
and database resource usage require separate measurements. The
[client-side scoring rules](design.md) continue to use client observations.
