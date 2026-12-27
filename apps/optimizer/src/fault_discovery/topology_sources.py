"""Derive directed dependencies independently from Kubernetes and store counters."""
from math import isfinite
import re
from urllib.parse import urlsplit


ROUTES = {"browse": "200", "checkout": "201"}
COUNTERS = {"store_dependency_requests_total", "store_http_requests_total"}


def _require(condition, issue):
    if not condition:
        raise ValueError(issue)


def _service(value, namespace, url=False):
    """Resolve only a Service in the measured namespace. Never perform a DNS lookup."""
    if url:
        parsed = urlsplit(value)
        _require(parsed.scheme == "http" and parsed.port == 8080 and not parsed.username
                 and not parsed.password and "@" not in parsed.netloc, "invalid upstream URL")
        value = parsed.hostname
    host = value.lower().removesuffix(".")
    name, _, suffix = host.partition(".")
    _require(re.fullmatch("[a-z][a-z0-9-]*", name) and not host.endswith(".")
             and suffix in ("", namespace, namespace + ".svc", namespace + ".svc.cluster.local"),
             "expected local Service DNS")
    return name


def configured(items, namespace, lab_uid):
    """Read Service selectors and workload endpoints. Return no raw Pod or Secret data."""
    services, workloads = {}, {}
    for item in items:
        kind = item["kind"]
        if kind not in ("Service", "Deployment", "StatefulSet"):
            continue
        meta = item["metadata"]
        if meta["namespace"] != namespace:
            continue
        name = meta["name"]
        dest = services if kind == "Service" else workloads
        _require(name not in dest and meta["uid"] and not meta.get("deletionTimestamp"),
                 f"duplicate or unstable {kind} {name}")
        dest[name] = item

    bindings, edges, issues = {}, set(), []
    _require(services.keys() == workloads.keys() and services, "incomplete Service or workload inventory")
    for name, service in sorted(services.items()):
        selector = service["spec"]["selector"]
        matches = [peer for peer, obj in workloads.items()
                   if selector.items() <= obj["spec"]["template"]["metadata"]["labels"].items()]
        _require(selector and matches == [name], f"ambiguous Service selector for {name}")
        obj = workloads[name]
        template = obj["spec"]["template"]
        sql = obj["kind"] == "StatefulSet"
        owner = template["metadata"]["labels"]["owner"]
        labels = {"owner": owner, "lab-uid": lab_uid, "app.kubernetes.io/name": name,
                  "app.kubernetes.io/component": "database" if sql else "http"}
        _require(all(labels.items() <= meta["labels"].items()
                     for meta in (service["metadata"], obj["metadata"], template["metadata"])),
                 f"owner or namespace mismatch for {name}")
        ports = service["spec"]["ports"]
        port = 5432 if sql else 8080
        _require(len(ports) == 1 and ports[0]["port"] == ports[0]["targetPort"] == port
                 and ports[0]["protocol"] == "TCP", f"wrong endpoint for {name}")
        bindings[name] = dict(owner=owner, kind=obj["kind"], uid=obj["metadata"]["uid"],
                              service_uid=service["metadata"]["uid"])
        if sql:
            _require(obj["spec"]["serviceName"] == name and owner in workloads
                     and workloads[owner]["kind"] == "Deployment", f"invalid database owner for {name}")
            continue
        _require(owner == name, f"invalid service owner for {name}")
        container, = template["spec"]["containers"]
        _require(container["name"] == name and not container.get("envFrom"), f"ambiguous inputs for {name}")
        seen = set()
        for entry in container.get("env", []):
            key = entry["name"]
            if key != "PGHOST" and not key.endswith(("_HOST", "_URL")):
                continue
            _require(key not in seen and "value" in entry and "valueFrom" not in entry,
                     f"unresolved or duplicate endpoint for {name}")
            seen.add(key)
            target = _service(entry["value"], namespace, key.endswith("_URL"))
            protocol = "sql" if key == "PGHOST" else "http"
            edges.add((protocol, name, target))
            if protocol == "http" and key.rsplit("_", 1)[0].lower() != target:
                issues.append(f"{name} {key} resolves to {target}")
    for protocol, source, target in sorted(edges):
        binding = bindings.get(target)
        if not binding or (binding["kind"] == "StatefulSet") != (protocol == "sql"):
            issues.append(f"{source} has an unresolved {protocol} target {target}")
        elif protocol == "sql" and binding["owner"] != source:
            issues.append(f"{source} does not own {target}")
    return {"bindings": bindings, "edges": sorted(map(list, edges)), "problems": issues}


def _window_samples(row, left, right):
    samples = []
    for stamp, raw in row["values"]:
        _require(type(stamp) in (float, int) and isfinite(stamp), "invalid scrape time")
        if left <= stamp < right:
            value = float(raw)
            _require(not isinstance(raw, bool) and value.is_integer() and value >= 0, "invalid counter value")
            samples.append((stamp, int(value)))
    return samples


def observed(calls, health, targets, window_ms):
    """Use actual increments inside the window. A historical total alone proves no call."""
    left, right = (t / 1000 for t in window_ms)
    _require(window_ms[1] - window_ms[0] == 40_000, "expected the shared 40-second window")
    routes = {route: set() for route in ROUTES}
    gateway, attempts = set(), set()
    issues, clocks, seen = [], {}, set()
    for row in health:
        labels = row["metric"]
        if labels.get("__name__") != "up" or labels.get("job") != "store":
            continue
        name = labels["role"]
        _require(name in targets and name not in clocks and labels["pod_uid"] == targets[name]["uid"]
                 and labels["pod"] == targets[name]["name"], "unexpected scrape identity")
        samples = _window_samples(row, left, right)
        times = [stamp for stamp, _ in samples]
        gaps = [b - a for a, b in zip([left] + times, times + [right])]
        if (len(times) < 7 or max(gaps) > 6 or any(gap <= 0 for gap in gaps[1:])
                or any(value != 1 for _, value in samples)):
            issues.append(f"incomplete scrape coverage for {name}")
        clocks[name] = times

    for row in calls:
        labels = row["metric"]
        metric = labels["__name__"]
        if labels.get("job") != "store" or metric not in COUNTERS:
            continue
        name, operation = labels["service"], labels["operation"]
        incoming = metric == "store_http_requests_total"
        if incoming and (name != "gateway" or operation not in ROUTES):
            continue
        if operation in ("health", "ready", "metrics", "readiness", "liveness"):
            continue
        _require(name in clocks and labels["role"] == name and labels["pod_uid"] == targets[name]["uid"]
                 and labels["pod"] == targets[name]["name"], "unexpected counter identity")
        route = operation if incoming else labels.get("route")
        protocol, target = labels.get("protocol"), labels.get("target")
        outcome = labels["outcome"]
        key = (metric, name, operation, route, protocol, target, outcome)
        _require(key not in seen, "duplicate counter series")
        seen.add(key)
        samples = _window_samples(row, left, right)
        if not samples:
            continue
        if [t for t, _ in samples] != clocks[name]:
            issues.append(f"unaligned counter for {name} {operation}")
            continue
        values = [value for _, value in samples]
        if any(b < a for a, b in zip(values, values[1:])):
            issues.append(f"counter reset for {name} {operation}")
            continue
        if values[-1] == values[0]:
            continue
        if incoming:
            if outcome == ROUTES[route]:
                gateway.add(route)
            continue
        if route not in ROUTES:
            issues.append(f"unattributed traffic from {name} {operation}")
            continue
        _require(protocol in ("sql", "http") and isinstance(target, str) and target, "invalid dependency labels")
        attempts.add((route, protocol, name, target))
        expected_status = "201" if target in ("order", "payment") else "200"
        if outcome == ("ok" if protocol == "sql" else expected_status):
            routes[route].add((protocol, name, target))
    for route, protocol, name, target in sorted(attempts):
        if (protocol, name, target) not in routes[route]:
            issues.append(f"{route}: no successful {protocol} call {name} -> {target}")
    for route in sorted(ROUTES.keys() - gateway):
        issues.append(f"missing successful Gateway traffic for {route}")
    return {"routes": {k: sorted(map(list, v)) for k, v in routes.items()}, "problems": sorted(set(issues))}


def reconcile(configuration, measurements, registry, reference):
    """Compare independently derived edges. Never fill gaps from the reference."""
    issues = [*configuration["problems"], *measurements["problems"]]
    nodes = [item["name"] for item in registry["targets"]]
    _require(registry["profile"] == "store-11-v1" and len(set(nodes)) == len(nodes) == 11
             and reference.keys() == ROUTES.keys(), "unexpected graph contract")
    expected = set()
    for item in registry["targets"]:
        name = item["name"]
        binding = configuration["bindings"].get(name)
        kind = "Deployment" if item["role"] == "http" else "StatefulSet"
        if not binding or binding["kind"] != kind or binding["owner"] != item.get("owner", name):
            issues.append(f"missing or incorrect owner for {name}")
    for name in sorted(configuration["bindings"].keys() - set(nodes)):
        issues.append("unexpected node " + name)

    def compare(source, required, found):
        for label, edges in (("missing", required - found), ("unexpected", found - required)):
            for protocol, caller, peer in sorted(edges):
                issues.append(f"{source}: {label} {protocol} {caller} -> {peer}")

    for route in ROUTES:
        required = {(protocol, a, b) for protocol, pairs in reference[route].items() for a, b in pairs}
        expected.update(required)
        compare(route, required, set(map(tuple, measurements["routes"][route])))
    _require(len(expected) == 12 and sum(e[0] == "http" for e in expected) == 7
             and sum(e[0] == "sql" for e in expected) == 5, "invalid reference edge counts")
    compare("configuration", expected, set(map(tuple, configuration["edges"])))
    return {"profile": registry["profile"], "nodes": nodes, "edges": configuration["edges"],
            "routes": measurements["routes"], "problems": sorted(set(issues))}
