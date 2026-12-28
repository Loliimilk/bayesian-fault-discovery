"""Cooldown for a single-writer Kind trial. Only call under the existing lab lock."""
from ipaddress import ip_address
import json
import time

from bootstrap_kind import NODE, CheckError, require
import check_readiness as cr
from cooldown import Guard, INTERVAL, DEADLINE, activity, freshness
from delay_session import Clock
from kind_db_checks import topology
from kind_services import inventory, ROLES
from kind_store import forward
from load_observer import _other_load, _targets
from prometheus_config import MONITOR, NAME
import record_run as rr
import recover_store
import telemetry


# Run from Gateway against validated pod IPs on the management port only.
PROBE = """
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json, sys

def get(host, path):
    conn = HTTPConnection(host, 9090, timeout=4)
    try:
        conn.request("GET", path)
        with conn.getresponse() as response:
            if response.status != 200:
                raise RuntimeError("Management probe failed")
            return json.load(response)
    finally:
        conn.close()

def inspect(pair):
    name, host = pair
    if get(host, "/readyz") != {"status": "ready"}:
        raise RuntimeError("Unready service")
    return name, get(host, "/activity")

with ThreadPoolExecutor(max_workers=6) as pool:
    print(json.dumps(dict(pool.map(inspect, json.load(sys.stdin).items()))))
"""


def probe(store, targets):
    pods = json.loads(store.lab.kube("get", "pods", "-A", "-o", "json"))["items"]
    require(not any(_other_load(p) for p in pods), "Competing load generator")
    _targets(pods, targets)
    by_uid = {p["metadata"]["uid"]: p for p in pods}
    hosts = {}
    for name in ROLES:
        pod = by_uid[targets[name]["uid"]]
        require(pod["spec"]["nodeName"] == NODE and not pod["spec"].get("hostNetwork")
                and not pod["metadata"].get("deletionTimestamp"), "Changed service pod")
        hosts[name] = str(ip_address(pod["status"]["podIP"]))
    require(len(set(hosts.values())) == len(ROLES), "Shared service IP")
    return activity(json.loads(store.run_in(targets, "gateway", "-c", PROBE, stdin=rr.encode(hosts))))


def inventory_check(store, initial):
    store.guard()
    cr.check_idle(store.lab)
    objects = store.objects()
    targets = inventory(objects, store.uid, store.revision)
    require(targets == initial["targets"] and topology(objects, store.uid) == initial["bindings"],
            "Trial targets or storage changed")
    return targets


def drain(store, initial, clock, save, stage):
    """Two quiet observations separated by at least five seconds."""
    deadline = clock.tick() + DEADLINE
    last = None
    attempt = 0
    while clock.tick() < deadline:
        attempt += 1
        targets = inventory_check(store, initial)
        try:
            counters = probe(store, targets)
        except CheckError as error:
            save(f"{stage}-{attempt:03d}", {"tick_ms": clock.tick(), "error": str(error)})
            last = None
        else:
            save(f"{stage}-{attempt:03d}", {"tick_ms": clock.tick(), "accepted": counters})
            if counters == last and clock.tick() <= deadline:
                return counters
            last = counters
        clock.wait(min(INTERVAL, max(0, deadline - clock.tick())))
    raise CheckError("Late requests did not drain")


def sample(store, initial, counters, binding):
    store.guard()
    state = cr.snapshot(store)
    for key in ("node", "targets", "bindings", "monitor"):
        require(initial[key] == state[key], "Trial identity changed: " + key)
    require(probe(store, state["targets"]) == counters, "Unexpected API traffic")
    started = time.monotonic_ns()
    now = cr.clock("Prometheus", lambda: float(telemetry.query(binding, "time()", None, "scalar")[1]))
    rows = telemetry.query(binding, telemetry.RAW, now, "matrix")
    ages = freshness(state["targets"], rows, now)
    elapsed_ms = (time.monotonic_ns() - started) / 1_000_000
    ages = {name: age + elapsed_ms for name, age in ages.items()}
    fingerprint = {key: state[key] for key in ("node", "targets", "bindings", "monitor")}
    fingerprint["objects"] = sorted([*key, uid] for key, uid in state["objects"].items())
    fingerprint["pressure"] = {key: state["engine"][key] for key in
                               ("swap_in_pages", "swap_out_pages", "memory_high_events")}
    return {"identity": fingerprint, "accepted": counters, "engine": state["engine"],
            "prometheus_seconds": now, "ages_ms": ages}


def recover_under_lock(store, run_id, head, archive_sha256, *, confirm, launch, clock=None):
    """A coordinator supplies a verified capture and the immediate next-start callback."""
    require(confirm == "restore-issued-checkouts" and callable(launch), "Explicit fixture restore required")
    clock = clock or Clock()
    initial, issued = recover_store.evidence(store, run_id, head, archive_sha256)
    folder = rr.safe_path(rr.ROOT, "runs/cooldown/" + run_id)
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)

    def save(name, value):
        raw = rr.encode(value)
        path = folder / (name + ".json")
        rr.publish(path, raw)
        require(path.read_bytes() == raw, "Recovery evidence write failed")

    save("intent", {"run_id": run_id, "archive_sha256": archive_sha256, "readiness_sha256": head,
                    "namespace_uid": store.uid, "utc": rr.utc()})
    counters = drain(store, initial, clock, save, "drain")

    def quiet():
        targets = inventory_check(store, initial)
        require(probe(store, targets) == counters, "Traffic during fixture maintenance")
        return targets

    def after_lookup(count):
        nonlocal counters
        expected = dict(counters)
        expected["payment"] += count
        counters = drain(store, initial, clock, save, "settle")
        require(counters == expected, "Unexpected traffic during payment lookup")

    recover_store.restore(store, issued, quiet, save, after_lookup)
    quiet()
    with forward(store.lab, MONITOR, "pod/" + NAME, 9090) as binding:
        guard = Guard(clock, lambda: sample(store, initial, counters, binding), save)
        guard.wait()
        return guard.launch(launch)
