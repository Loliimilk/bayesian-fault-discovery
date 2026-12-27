"""Audit raw Prometheus range vectors without resampling or filling missing values."""
from http.client import HTTPConnection
import json
from math import isfinite
from urllib.parse import urlencode

from bootstrap_kind import NAMESPACE, require
from kind_postgres import HOSTS
from kind_services import ROLES
from prometheus_config import INTERVAL, POD_CPU, POD_MEMORY


WINDOW = 60
HTTP = 'store_http_requests_total{job="store"}'
DEPENDENCY = 'store_dependency_requests_total{job="store"}'
TRAFFIC = {
    "operations": f"sum by (service, operation, outcome) (rate({HTTP}[1m]))",
    "dependencies": f"sum by (service, operation, protocol, target, outcome) (rate({DEPENDENCY}[1m]))",
    "p99": 'histogram_quantile(0.99, sum by (service, operation, le) '
           '(rate(store_http_request_duration_seconds_bucket{job="store"}[1m])))',
}
INFO = "store_service_info"
CPU = "store_process_cpu_seconds_total"
RSS = "store_process_resident_memory_bytes"
READY = "store_sql_ready"
AGE = "store_sql_ready_age_seconds"
UNITS = {"up": "boolean", INFO: "boolean", CPU: "CPU seconds", RSS: "bytes", READY: "boolean",
         AGE: "seconds", POD_CPU: "CPU seconds", POD_MEMORY: "bytes"}
RAW = '{job=~"store|kubelet",__name__=~"' + "|".join(UNITS) + '"}[' + str(WINDOW) + 's]'


def query(binding, expression, end, result_type):
    conn = HTTPConnection(binding, timeout=10)
    try:
        params = {"query": expression}
        if end is not None:
            params["time"] = end
        conn.request("GET", "/api/v1/query?" + urlencode(params))
        with conn.getresponse() as response:
            require(response.status == 200, "Prometheus query failed")
            body = json.load(response)
            require(body["status"] == "success" and not body.get("warnings")
                    and body["data"]["resultType"] == result_type, "Incomplete Prometheus query")
            return body["data"]["result"]
    finally:
        conn.close()


def audit(targets, rows, end):
    """Match service identity, SQL probe age and native kubelet timestamps in one window."""
    problems, series = [], []
    start = end - WINDOW
    remaining = list(rows)

    def check(name, metric, labels, aligned=None):
        source = labels["job"]
        key = f"{name}/{metric}"
        matches = [r for r in remaining if r["metric"]["__name__"] == metric
                   and labels.items() <= r["metric"].items()]
        record = {"target": name, "metric": metric, "source": source, "unit": UNITS[metric],
                  "scrape_seconds": INTERVAL, "count": 0}
        series.append(record)
        if len(matches) != 1:
            problems.append(key + (": missing" if not matches else ": ambiguous"))
            return []
        row = matches[0]
        remaining.remove(row)
        values = [float(v) for _, v in row["values"]]
        times = [float(t) for t, _ in row["values"]]
        record["count"] = len(times)
        native = metric in (POD_CPU, POD_MEMORY)
        gap_limit = 20 if native else INTERVAL + 1
        gaps = [b - a for a, b in zip([start] + times, times + [end])]
        if (len(times) < (3 if native else WINDOW // INTERVAL)
                or not all(start < t <= end for t in times)
                or any(d <= 0 for d in gaps[:-1]) or max(gaps) > gap_limit):
            problems.append(key + ": incomplete or stale timestamps")
        if aligned is not None and times != aligned:
            problems.append(key + ": mismatched scrape times")
        if any(not isfinite(v) or v < 0 for v in values):
            problems.append(key + ": invalid value")
        if metric in ("up", INFO, READY) and any(v != 1 for v in values):
            problems.append(key + ": failed check")
        if metric == AGE and any(v > 2 * INTERVAL for v in values):
            problems.append(key + ": stale SQL probe")
        if metric in (CPU, POD_CPU) and any(b < a for a, b in zip(values, values[1:])):
            problems.append(key + ": counter reset")
        if metric in (RSS, POD_MEMORY) and any(v == 0 for v in values):
            problems.append(key + ": empty memory reading")
        if times and all(isfinite(t) for t in times):
            record.update(first=times[0], last=times[-1], max_gap_seconds=round(max(gaps), 3))
        return times

    require(set(targets) == set(ROLES) | set(HOSTS.values()), "Expected all eleven store targets")
    check("node", "up", {"job": "kubelet"})
    for name in ROLES:
        target = targets[name]
        labels = {"job": "store", "role": name, "pod": target["name"], "pod_uid": target["uid"]}
        times = check(name, "up", labels)
        labels["service"] = name
        for metric in (INFO, CPU, RSS):
            check(name, metric, labels, times)
        if name in HOSTS:
            labels["database"] = HOSTS[name]
            for metric in (READY, AGE):
                check(HOSTS[name], metric, labels, times)
    for name, target in targets.items():
        labels = {"job": "kubelet", "namespace": NAMESPACE, "pod": target["name"]}
        for metric in (POD_CPU, POD_MEMORY):
            check(name, metric, labels)
    if remaining:
        problems.append(f"Unexpected or ambiguous series: {len(remaining)}")
    return {"start_exclusive": start, "end_inclusive": end, "series": series, "problems": problems}
