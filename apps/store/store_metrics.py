"""Per-process Prometheus counters and cumulative histograms for store traffic."""
from bisect import bisect_left
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import os
from pathlib import Path
from threading import Lock
from time import perf_counter_ns, process_time


SERVICES = ("gateway", "catalog", "inventory", "pricing", "order", "payment")
OPERATIONS = {
    ("GET", "/api/cities"): "cities",
    ("GET", "/api/stores"): "stores",
    ("GET", "/api/products"): "browse",
    ("POST", "/api/orders"): "checkout",
    ("POST", "/internal/availability"): "availability",
    ("POST", "/internal/prices"): "prices",
    ("POST", "/internal/quotes"): "quote",
    ("POST", "/internal/authorizations"): "authorize",
    ("GET", "/internal/authorizations"): "lookup",
    **{("GET", path): "storefront" for path in ("/", "/styles.css", "/app.js", "/checkout.mjs")},
}
# Keep exact integer comparisons at the 500 ms and 5 s client thresholds.
LIMITS_MS = (5, 10, 25, 50, 100, 150, 250, 400, 500, 800, 1000, 1500, 2000, 5000, 10000)
LIMITS_NS = tuple(ms * 1_000_000 for ms in LIMITS_MS)
BOUNDARIES = tuple(str(ms / 1000) for ms in LIMITS_MS) + ("+Inf",)
ROUTE_HEADER = "X-Store-Route"
ROUTES = ("browse", "checkout")
_ACTIVE = ContextVar("store_request", default=None)


def resident_bytes():
    """Current Linux RSS. Do not substitute peak usage or report missing data as zero."""
    try:
        pages = int(Path("/proc/self/statm").read_text(encoding="ascii").split()[1])
        return pages * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError, AttributeError):
        return None


@dataclass
class Observation:
    outcome: str = "error"

    def response(self, status):
        self.outcome = str(status) if type(status) is int and 100 <= status <= 599 else "other"


class Distribution:
    def __init__(self):
        self.bins = [0] * len(BOUNDARIES)
        self.total_ns = 0

    def add(self, elapsed_ns):
        self.bins[bisect_left(LIMITS_NS, elapsed_ns)] += 1
        self.total_ns += elapsed_ns


class Metrics:
    def __init__(self, service):
        if service not in SERVICES:
            raise ValueError("Unsupported store service")
        self.service = service
        self.lock = Lock()
        self.sql_check = None
        self.samples = {"http": {}, "dependency": {}}

    @contextmanager
    def request(self, method, path, routes=()):
        operation = OPERATIONS.get((method, path.partition("?")[0]), "unmatched")
        # Only Gateway assigns the public route. Never turn arbitrary header
        # values or request paths into time series labels.
        if self.service == "gateway":
            route = operation if operation in ROUTES else "other"
        else:
            route = routes[0] if len(routes) == 1 and routes[0] in ROUTES else "other"
        token = _ACTIVE.set((self, operation, route))
        try:
            with self.measure("http", operation) as event:
                yield event
        finally:
            _ACTIVE.reset(token)

    @contextmanager
    def measure(self, family, operation, protocol=None, target=None, route=None):
        event = Observation()
        start = perf_counter_ns()
        try:
            yield event
        finally:
            elapsed = perf_counter_ns() - start
            key = (operation, event.outcome, protocol, target, route)
            with self.lock:
                rows = self.samples[family]
                if key not in rows:
                    rows[key] = Distribution()
                rows[key].add(elapsed)

    def record_readiness(self, available):
        # Only the five database owners run a SQL check on /readyz.
        if self.service != "gateway":
            with self.lock:
                self.sql_check = (int(bool(available)), perf_counter_ns())

    def render(self):
        # Copy under the lock so a concurrent observation cannot split count and buckets.
        with self.lock:
            sql_check = self.sql_check
            snapshot = {name: [(key, tuple(row.bins), row.total_ns) for key, row in sorted(rows.items())]
                        for name, rows in self.samples.items()}
        service = f'service="{self.service}"'
        lines = ["# TYPE store_service_info gauge", f"store_service_info{{{service}}} 1",
                 "# TYPE store_process_cpu_seconds_total counter",
                 f"store_process_cpu_seconds_total{{{service}}} {process_time()}"]
        if sql_check is not None:
            value, checked = sql_check
            labels = f'{service},database="{self.service}-db"'
            age = (perf_counter_ns() - checked) / 1e9
            lines.extend(["# TYPE store_sql_ready gauge", f"store_sql_ready{{{labels}}} {value}",
                          "# TYPE store_sql_ready_age_seconds gauge", f"store_sql_ready_age_seconds{{{labels}}} {age}"])
        rss = resident_bytes()
        if rss is not None:
            lines.extend(["# TYPE store_process_resident_memory_bytes gauge",
                          f"store_process_resident_memory_bytes{{{service}}} {rss}"])
        for family, rows in snapshot.items():
            counter = f"store_{family}_requests_total"
            histogram = f"store_{family}_request_duration_seconds"
            counts = [f"# TYPE {counter} counter"]
            durations = [f"# TYPE {histogram} histogram"]
            for (operation, outcome, protocol, target, route), bins, total_ns in rows:
                labels = f'{service},operation="{operation}",outcome="{outcome}"'
                if protocol:
                    labels += f',protocol="{protocol}",target="{target}",route="{route}"'
                count = 0
                for upper, size in zip(BOUNDARIES, bins):
                    count += size
                    durations.append(f'{histogram}_bucket{{{labels},le="{upper}"}} {count}')
                counts.append(f"{counter}{{{labels}}} {count}")
                durations.append(f"{histogram}_sum{{{labels}}} {total_ns / 1_000_000_000}")
                durations.append(f"{histogram}_count{{{labels}}} {count}")
            lines.extend(counts)
            lines.extend(durations)
        return ("\n".join(lines) + "\n").encode("ascii")


def route_headers():
    active = _ACTIVE.get()
    if active is None or active[2] not in ROUTES:
        return {}
    return {ROUTE_HEADER: active[2]}


@contextmanager
def dependency(protocol, peer):
    """Only business handlers establish a caller. Readiness and maintenance do not."""
    active = _ACTIVE.get()
    if active is None:
        yield Observation()
        return
    metrics, operation, route = active
    if protocol == "sql":
        target = peer + "-db" if peer == metrics.service and peer in SERVICES[1:] else "other"
    elif protocol == "http":
        target = peer.lower() if peer.lower() in SERVICES else "other"
    else:
        raise ValueError("Unsupported dependency protocol")
    with metrics.measure("dependency", operation, protocol, target, route) as event:
        yield event
