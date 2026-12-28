"""Collect an immutable trial archive and replay its raw client evidence."""
from hashlib import sha256
from http.client import HTTPException
import json
from math import isfinite
from pathlib import Path
import subprocess
import sys

from bootstrap_kind import NAMESPACE, NODE, CheckError, require
from check_platform import clock
from kind_store import forward
from kind_db_checks import topology
from kind_services import inventory
from load_export import SUFFIXES, copy_capture
from load_observer import observe
from prometheus_config import MONITOR, NAME
from reconcile_orders import reconcile
import record_run as rr
import telemetry

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps/optimizer/src"))
from fault_discovery.client_context import score_observed
import trial_exposure
from fault_discovery.client_score import DEADLINE_MS
from fault_discovery.topology_sources import configured


SCRIPTS = ("tools/guarded_trial.py", "tools/trial_exposure.py", "tools/kind_delay.py",
           "tools/delay_session.py", "tools/plan_delay.py", "tools/network_state.py",
           "tools/kind_cooldown.py", "tools/recover_store.py", "tools/cooldown.py",
           "load/store.js", "apps/store/journal_audit.py", "tools/load_observer.py",
           "tools/load_export.py", "tools/load_evidence.py", "tools/kind_load.py", "tools/telemetry.py",
           "apps/optimizer/src/fault_discovery/client_capture.py",
           "apps/optimizer/src/fault_discovery/client_context.py",
           "apps/optimizer/src/fault_discovery/client_score.py",
           "apps/optimizer/src/fault_discovery/topology_sources.py", "tools/freeze_topology.py",
           "apps/store/store_metrics.py", "apps/store/downstream.py", "apps/store/http_service.py")
DIAGNOSTIC_ERRORS = (CheckError, HTTPException, OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError)


def scripts():
    return {name: sha256((ROOT / name).read_bytes()).hexdigest() for name in SCRIPTS}


def _audit_journals(store, targets):
    def read(action, flag, owner, *args):
        require((action, flag, args) == ("exec", "-T", ("python", "-B", "journal_audit.py"))
                and owner in ("order", "payment"), "Only read-only journal checks are allowed")
        return store.run_in(targets, owner, "journal_audit.py")

    try:
        return reconcile(read)
    except DIAGNOSTIC_ERRORS:
        return {"settled": False, "reasons": ["audit_unavailable"]}


def _metrics(lab, before, end):
    rows, calls, traffic, problems = [], [], {}, []
    try:
        pod = json.loads(lab.kube("get", "pod", NAME, "-n", MONITOR, "-o", "json"))
        monitor = before["monitor"]
        require(pod["metadata"]["uid"] == monitor["Pod"], "Prometheus was replaced")
        state, = pod["status"]["containerStatuses"]
        require(state["ready"] and state["containerID"] == monitor["container"]
                and state["restartCount"] == monitor["restarts"], "Prometheus was restarted")
        with forward(lab, MONITOR, "pod/" + NAME, 9090) as binding:
            clock("Prometheus", lambda: float(telemetry.query(binding, "time()", None, "scalar")[1]))
            rows = telemetry.query(binding, telemetry.RAW, end, "matrix")
            for key, expression in telemetry.TRAFFIC.items():
                traffic[key] = telemetry.query(binding, expression, end, "vector")
                if not traffic[key]:
                    problems.append("empty " + key)
                gateway = {row["metric"]["operation"] for row in traffic[key]
                           if row["metric"].get("service") == "gateway" and isfinite(float(row["value"][1]))}
                for operation in ("browse", "checkout"):
                    if operation not in gateway:
                        problems.append(f"missing gateway {operation} {key}")
            # Route and Pod identity are lost in the aggregate rate queries.
            counters = '{job="store",__name__=~"store_(http|dependency)_requests_total"}'
            calls = telemetry.query(binding, counters + f"[{telemetry.WINDOW}s]", end, "matrix")
            if not calls:
                problems.append("missing business counters")
    except DIAGNOSTIC_ERRORS:
        problems.append("monitoring identity, clock or query unavailable")
    try:
        report = telemetry.audit(before["targets"], rows, end)
    except DIAGNOSTIC_ERRORS:
        report = {"series": [], "problems": ["invalid resource series"]}
    return {"end_seconds": end, "range_seconds": telemetry.WINDOW, "raw": rows, "traffic": traffic, "calls": calls,
            "series": report["series"], "problems": problems + report["problems"]}


def _read(directory, name):
    return rr.safe_path(directory, name).read_bytes()


def _score(plan, docs, context, directory):
    uid = context["generator"]["uid"]

    def text(suffix):
        return _read(directory, uid + "." + suffix).decode("utf-8")

    events = text("events.jsonl").splitlines()
    if "start_event" in context:
        require(len(events) >= 2 and context["start_event"] == events[1], "Live and exported starts differ")
    exposure = trial_exposure.verify(plan, context) if any(plan["delays_ms"]) else None
    return score_observed(plan, context, docs[1]["data"]["store.js"].encode(),
                          events=events, metrics=text("metrics.jsonl").splitlines(),
                          summary=text("summary.json"), exposure=exposure)


def _journal_check(directory, uid, score, journals):
    # A committed order may outlive its client deadline. Compare the whole
    # run against a lower bound without relabeling any timeout as a success.
    checkout = score["operations"]["checkout"]
    if checkout["K"] is None or not journals["settled"]:
        return journals
    successes = 0
    for line in _read(directory, uid + ".events.jsonl").splitlines():
        event = json.loads(line)
        if (event["type"] == "terminal" and event["operation"] == "checkout"
                and event["status"] == 201 and not event["has_error"]
                and event["error_code"] == 0 and event["elapsed_ms"] <= DEADLINE_MS):
            successes += 1
    counts = journals["order"]["counts"]
    consistent = (successes <= counts["confirmed"] and sum(counts.values()) <= checkout["counts"]["client_start"])
    return {**journals, "client_confirmations": successes, "settled": consistent,
            "reasons": [] if consistent else ["client_journal_count_mismatch"]}


def _files(docs, uid, count):
    names = ["intent.json", "initial.json", "reader.json", "context.json", "metrics.json", "journals.json", "score.json"]
    names.extend(obj["kind"] + ".json" for obj in docs)
    names.extend(f"sample-{i:03d}.json" for i in range(count))
    names.extend(uid + "." + suffix for suffix in SUFFIXES)
    return names


def _hashes(directory, names):
    return {name: sha256(_read(directory, name)).hexdigest() for name in names}


def verify(directory, plan, head, docs, expected):
    """Check the independently retained digest and recompute both operation scores."""
    raw = _read(directory, "archive.json")
    require(sha256(raw).hexdigest() == expected, "Archive digest mismatch")
    archive = json.loads(raw)
    require(archive["version"] == 1 and archive["run_id"] == plan["run_id"]
            and archive["readiness_sha256"] == head and archive["scripts"] == scripts(),
            "Archive belongs to another run or revision")
    uid, count = archive["capture_id"], archive["sample_count"]
    require(type(count) is int and 0 <= count <= 60, "Unexpected observation count")
    names = _files(docs, uid, count)
    require(archive["files"] == _hashes(directory, names), "Changed or missing evidence")
    intent = json.loads(_read(directory, "intent.json"))
    require(intent["run_id"] == plan["run_id"] and intent["readiness_sha256"] == head
            and intent["resources_sha256"] == rr.digest(docs)
            and intent["namespace"] == docs[0]["metadata"]["name"], "Submission intent mismatch")
    uids = {}
    for doc in docs:
        receipt = json.loads(_read(directory, doc["kind"] + ".json"))
        require(receipt["name"] == doc["metadata"]["name"] and receipt["uid"], "Resource receipt mismatch")
        uids[doc["kind"]] = receipt["uid"]
    context = json.loads(_read(directory, "context.json"))
    initial = json.loads(_read(directory, "initial.json"))
    if any(plan["delays_ms"]):
        require(context["exposure"]["readiness_sha256"] == head and context.get("start_event"),
                "Unbound delay or missing live start")
    require(initial["targets"] == context["before"] and initial["node"] == context["node_uid"]
            and initial["bindings"] == context["bindings_before"] and initial["monitor"]["Pod"] == context["monitor_uid"],
            "Initial store snapshot mismatch")
    require(context["resources"] == uids and context["job_uid"] == uids["Job"]
            and context["generator"]["uid"] == uid and context["namespace_uid"] == intent["namespace_uid"]
            and context["samples"] == [json.loads(_read(directory, f"sample-{i:03d}.json")) for i in range(count)],
            "Observation or resource mismatch")
    score = _score(plan, docs, context, directory)
    require(rr.encode(score) == _read(directory, "score.json"), "Replayed client score differs")
    return {"archive_sha256": expected, "score": score,
            "telemetry_problems": json.loads(_read(directory, "metrics.json"))["problems"],
            "journals": _journal_check(directory, uid, score, json.loads(_read(directory, "journals.json")))}


def seal(directory, plan, head, docs, context, copied, metrics, journals):
    uid = context["generator"]["uid"]
    count = len(context["samples"])
    required = [uid + "." + suffix for suffix in SUFFIXES]
    require(copied == _hashes(directory, required), "Export changed before sealing")
    for name, result in (("context", context), ("metrics", metrics), ("journals", journals)):
        rr.publish(directory / (name + ".json"), rr.encode(result))
    score = _score(plan, docs, context, directory)
    rr.publish(directory / "score.json", rr.encode(score))
    archive = {"version": 1, "run_id": plan["run_id"], "capture_id": uid, "readiness_sha256": head,
               "scripts": scripts(), "sample_count": count, "files": _hashes(directory, _files(docs, uid, count))}
    rr.publish(directory / "archive.json", rr.encode(archive))
    return verify(directory, plan, head, docs, rr.digest(archive))


def _configuration(objects, store_uid, before):
    snapshot = configured(objects, NAMESPACE, store_uid)
    for name, binding in snapshot["bindings"].items():
        if (before["objects"].get((binding["kind"], name)) != binding["uid"]
                or before["objects"].get(("Service", name)) != binding["service_uid"]):
            snapshot["problems"].append("workload or Service replaced: " + name)
    return snapshot


def collect(store, before, plan, head, docs, directory, *, watch=None):
    lab = store.lab
    uids = {o["kind"]: json.loads(_read(directory, o["kind"] + ".json"))["uid"] for o in docs}
    samples, generator = observe(lab, docs, uids, before, directory, watch=watch)
    store.guard()
    copied = copy_capture(lab, plan, uids, generator["uid"], directory)
    objects = store.objects()
    after = inventory(objects, store.uid, store.revision)
    bindings = topology(objects, store.uid)
    node = json.loads(lab.kube("get", "node", NODE, "-o", "json"))
    require(node["metadata"]["uid"] == before["node"], "Kind node replaced")
    context = {"run_id": plan["run_id"], "manifest_sha256": plan["manifest_sha256"],
               "snapshot_sha256": plan["snapshot_sha256"], "script_sha256": plan["generator"]["sha256"],
               "namespace_uid": store.uid, "resources": uids, "job_uid": uids["Job"],
               "node": NODE, "node_uid": before["node"], "monitor_uid": before["monitor"]["Pod"],
               "bindings_before": before["bindings"], "bindings_after": bindings,
               "before": before["targets"], "after": after, "engine_before": before["engine"],
               "generator": generator, "samples": samples}
    if watch is not None:
        context["start_event"] = watch.started
        if watch.session:
            context["exposure"] = watch.proof
    if after == before["targets"] and bindings == before["bindings"]:
        journals = _audit_journals(store, after)
    else:
        journals = {"settled": False, "reasons": ["store_identity_changed"]}
    try:
        context["configuration"] = _configuration(objects, store.uid, before)
    except DIAGNOSTIC_ERRORS as error:
        # Keep the primary client result even if the graph cannot be qualified.
        context["configuration"] = {"bindings": {}, "edges": [], "problems": [
            "invalid dependency configuration: " + type(error).__name__]}
    # Use the same endpoint as the client coverage deadline. Do not query
    # "now" after waiting for the generator to drain and the export to finish.
    try:
        first = _read(directory, generator["uid"] + ".events.jsonl").split(b"\n", 1)[0]
        setup = json.loads(first)
        require(setup["type"] == "setup" and type(setup["ms"]) is int and setup["run_id"] == plan["run_id"],
                "Missing setup")
        anchor = context["exposure"]["first_ms"] if any(plan["delays_ms"]) else setup["ms"] + 15_000
        metrics = _metrics(lab, before, (anchor + 50_000) / 1000)
    except DIAGNOSTIC_ERRORS:
        metrics = {"problems": ["cannot anchor monitoring window"]}
    store.guard()
    rr.verify(plan["run_id"], head)
    return seal(directory, plan, head, docs, context, copied, metrics, journals)
