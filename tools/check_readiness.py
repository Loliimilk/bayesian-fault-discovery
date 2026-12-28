"""Read-only admission checks for the idle Kind store, before any trial starts."""
from http.client import HTTPException
import json
from math import isfinite
import subprocess
import time
from uuid import UUID

from bootstrap_kind import NAMESPACE, NODE, CheckError, locked_lab, require
from check_platform import CLOCK_LIMIT, check_node, clock, docker_time
from footprint import ENGINE_SCRIPT, GIB, MIB, engine_fields
from kind_databases import clean_revision
from kind_db_checks import single, topology
from kind_postgres import HOSTS
from kind_services import ROLES, inventory
from kind_store import Store, forward
from kind_telemetry import identity, node_inputs
from local_env import ROOT
from network_state import POD_NETWORK, idle_network
from prometheus_config import INTERVAL, MONITOR, NAME, manifests
from telemetry import HTTP, RAW, WINDOW, audit, query
from trial_store import baseline


# Include the ingestion delay so the whole raw window belongs to the current pods.
STABLE_SECONDS = WINDOW + INTERVAL + CLOCK_LIMIT
NODE_COUNTERS = "printf 'sample\\n' | " + ENGINE_SCRIPT + """
cat /sys/fs/cgroup/memory.current /sys/fs/cgroup/memory.max
cat /sys/fs/cgroup/memory.events
"""


def check_idle(lab):
    jobs = json.loads(lab.kube("get", "jobs", "-A", "-o", "json"))["items"]
    for job in jobs:
        status = job.get("status", {})
        complete = any(c["type"] in ("Complete", "Failed") and c["status"] == "True"
                       for c in status.get("conditions", []))
        require(complete and not status.get("active") and not status.get("terminating"),
                "Active or pending Job: " + job["metadata"]["name"])
    check_no_chaos(lab)


def check_no_chaos(lab):
    check_chaos_resources(lab, observing_network=False)


def check_chaos_resources(lab, *, observing_network):
    # The cluster can be qualified before Chaos Mesh is installed. A failed
    # discovery call must never be treated as an empty resource list.
    crds = json.loads(lab.kube("get", "crds", "-o", "json"))["items"]
    for crd in crds:
        name = crd["metadata"]["name"]
        # During joint observations the delay session inspects both collections
        # directly and verifies ownership, contents and controller acknowledgments.
        if observing_network and name in (POD_NETWORK, "networkchaos.chaos-mesh.org"):
            continue
        if name.endswith("chaos.chaos-mesh.org") or name in {
                "schedules.chaos-mesh.org", "workflows.chaos-mesh.org"}:
            items = json.loads(lab.kube("get", name, "-A", "-o", "json"))["items"]
            if name == POD_NETWORK:
                idle_network(lab, items)
            else:
                require(items == [], f"Possible active experiment: {name}")


def check_resources(node, counters):
    conditions = {c["type"]: c["status"] for c in node["status"]["conditions"]}
    for kind in ("MemoryPressure", "DiskPressure", "PIDPressure"):
        require(conditions.get(kind) == "False", f"Node {kind} is present or unknown")
    fields, current, limit, *events = counters.splitlines()
    try:
        engine = engine_fields(fields)
    except RuntimeError as error:
        raise CheckError("Invalid engine memory or disk counters") from error
    counts = dict(row.split() for row in events)
    require(int(counts["oom"]) == int(counts["oom_kill"]) == 0, "Kind cgroup recorded an OOM event")
    free = engine["available"]
    if limit != "max":
        free = min(free, int(limit) - int(current))
    require(free >= 1536 * MIB, f"Kind memory headroom {free // MIB} MiB is below 1536 MiB")
    require(engine["disk_free"] >= 2 * GIB, "Kind filesystem has less than 2 GiB free")
    return {**engine, "memory_high_events": int(counts["high"])}


def stable_pod(pod, now):
    name, status = pod["metadata"]["name"], pod["status"]
    runtime = single(status.get("containerStatuses", []), f"{name}: expected one running container")
    for field in ("state", "lastState"):
        reason = runtime.get(field, {}).get("terminated", {}).get("reason")
        require(reason != "OOMKilled", f"{name}: OOMKilled")
    require(not pod["metadata"].get("deletionTimestamp") and status["phase"] == "Running"
            and runtime["ready"] and "running" in runtime["state"], f"{name}: not running and ready")
    condition = single([c for c in status["conditions"] if c["type"] == "Ready"],
                       f"{name}: missing or ambiguous Ready condition")
    require(condition["status"] == "True", f"{name}: not Ready")
    for stamp in (condition["lastTransitionTime"], runtime["state"]["running"]["startedAt"]):
        require(now - docker_time(stamp) >= STABLE_SECONDS, f"{name}: stable for less than {STABLE_SECONDS}s")


def snapshot(store):
    lab = store.lab
    check_idle(lab)
    node = json.loads(lab.kube("get", "node", NODE, "-o", "json"))
    check_node(lab.versions, [node])
    engine = check_resources(node, lab.docker("exec", NODE, "sh", "-ec", NODE_COUNTERS))
    now = clock("Kind node", lambda: float(lab.docker("exec", NODE, "date", "+%s.%N")))
    objects = store.objects()
    ids = {}
    for obj in objects:
        kind, meta = obj["kind"], obj["metadata"]
        if kind == "Pod" and obj["status"]["phase"] != "Succeeded":
            stable_pod(obj, now)
        if kind in ("Deployment", "StatefulSet"):
            status = obj["status"]
            require(status.get("observedGeneration") == meta["generation"]
                    and status.get("replicas") == status.get("updatedReplicas") == 1
                    and not obj["spec"].get("paused"), f"{meta['name']}: rollout incomplete or paused")
            if kind == "StatefulSet":
                require(status.get("currentRevision") and status["currentRevision"] == status.get("updateRevision"),
                        f"{meta['name']}: pending database revision")
        if kind in ("Deployment", "StatefulSet", "Service", "PersistentVolumeClaim"):
            ids[kind, meta["name"]] = meta["uid"]
            require(meta["uid"] and not meta.get("deletionTimestamp"), f"Unstable {kind} {meta['name']}")
    targets = inventory(objects, store.uid, store.revision)
    bindings = topology(objects, store.uid)
    monitor = identity(lab, manifests(store.uid, *node_inputs(lab)))
    pod = json.loads(lab.kube("get", "pod", NAME, "-n", MONITOR, "-o", "json"))
    require(pod["metadata"]["uid"] == monitor["Pod"], "Prometheus pod UID changed")
    stable_pod(pod, now)
    return {"node": node["metadata"]["uid"], "objects": ids, "targets": targets,
            "bindings": bindings, "monitor": monitor, "engine": engine}


def compare(before, after):
    for name, old in before["targets"].items():
        new = after["targets"][name]
        require(old["uid"] == new["uid"], f"{name}: pod UID changed")
        require(old["restarts"] == new["restarts"], f"{name}: restart count changed")
        require(old == new, f"{name}: container or image changed")
    for key in ("node", "objects", "bindings", "monitor"):
        require(before[key] == after[key], f"{key}: UID, storage or runtime identity changed")
    for key in ("swap_in_pages", "swap_out_pages", "memory_high_events"):
        require(before["engine"][key] == after["engine"][key], f"Engine memory pressure: {key} changed")


def check_data(store, targets):
    try:
        expected, _ = baseline()
    except RuntimeError as error:
        raise CheckError("Cannot verify the pinned baseline") from error
    probe = (ROOT / "apps/store/kind_probe.py").read_text(encoding="utf-8")
    migrations = set()
    for name in ROLES:
        clock(name, lambda: float(store.run_in(targets, name, "-c", "import time; print(time.time())")))
        if name not in HOSTS:
            continue

        db_pod = targets[HOSTS[name]]["name"]
        disk = store.lab.kube("exec", "-n", NAMESPACE, db_pod, "-c", "postgres", "--",
                              "df", "-Pk", "/var/lib/postgresql/data")
        require(int(disk.splitlines()[-1].split()[3]) * 1024 >= 2 * GIB,
                f"{HOSTS[name]}: less than 2 GiB free on the Kind backing filesystem")

        def sql_clock():
            result = json.loads(store.run_in(targets, name, "-c", probe, "--baseline",
                                             stdin=json.dumps(expected[name]).encode()))
            if "error" in result:
                if result["error"] == "Unexpected initial rows":
                    raise CheckError(f"{name}-db: initial rows differ from baseline")
                raise CheckError(f"{name}-db: cannot verify schema, privileges or migrations")
            counts = {table: len(rows) for table, rows in expected[name].items()}
            require(result["rows"] == counts, f"{name}-db: wrong initial row counts")
            require(result["server"] // 10000 == 16 and set(result["versions"]) == {"1", "2"},
                    f"{name}-db: wrong PostgreSQL version or migrations")
            migrations.update(UUID(value) for value in result["versions"].values())
            return float(result["epoch"])

        clock(HOSTS[name], sql_clock)
    require(len(migrations) == 10, "Reused migration identity across databases")


def check_telemetry(binding, targets):
    now = clock("Prometheus", lambda: float(query(binding, "time()", None, "scalar")[1]))
    end = now - INTERVAL
    rows = query(binding, RAW, end, "matrix")
    report = audit(targets, rows, end)
    require(not report["problems"], "Telemetry: " + ", ".join(report["problems"][:3]))
    scrape_times = {r["metric"]["role"]: [t for t, _ in r["values"]] for r in rows
                    if r["metric"]["__name__"] == "up" and r["metric"]["job"] == "store"}
    for row in query(binding, HTTP + f"[{WINDOW}s]", end, "matrix"):
        labels = row["metric"]
        samples = row["values"]
        role = labels["service"]
        require(role in ROLES and labels["pod_uid"] == targets[role]["uid"], "Unexpected traffic source")
        values = [float(v) for _, v in samples]
        require([t for t, _ in samples] == scrape_times[role] and isfinite(values[0]) and values[0] >= 0
                and all(v == values[0] for v in values), f"{role}: recent traffic or incomplete counter")
    return len(report["series"])


def verify_store(store):
    start, wall = time.monotonic(), time.time()
    before = snapshot(store)
    check_data(store, before["targets"])
    with forward(store.lab, MONITOR, "pod/" + NAME, 9090) as binding:
        inspected = time.monotonic()
        count = check_telemetry(binding, before["targets"])
    store.guard()
    compare(before, snapshot(store))
    store.guard()
    elapsed = time.monotonic() - start
    require(abs(time.time() - wall - elapsed) <= 0.25, "Wall clock changed during preflight")
    require(time.monotonic() - inspected <= 3 * INTERVAL, "Telemetry expired during final checks")
    print(f"Verified 11 stable targets, five initial datasets and {count} telemetry series")
    return before


def preflight(context):
    try:
        with locked_lab(context, check_resources=True, existing_only=True) as lab:
            uid = lab.run("status")
            verify_store(Store(lab, uid, clean_revision(), None))
    except (IndexError, AttributeError, OverflowError) as error:
        raise CheckError("Incomplete readiness data") from error
    except (HTTPException, subprocess.SubprocessError) as error:
        raise CheckError("Cannot verify the lab or query Prometheus") from error
