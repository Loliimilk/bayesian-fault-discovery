"""Preview bounded NetworkChaos delays. Never submit or enable an experiment."""
import argparse
from contextlib import redirect_stdout
import json
import re
import subprocess
import sys
from uuid import UUID

from bootstrap_kind import NAMESPACE, NODE, CheckError, locked_lab, require
from inspect_space import store_space
from fault_discovery.fault_space import DelayCommand
from kind_chaos import INJECT, items, verify_release
from kind_db_checks import single
import kind_postgres
import kind_services
from kind_store import Store
import record_run as rr


DURATION = "100s"
DB_OWNERS = {host: owner for owner, host in kind_postgres.HOSTS.items()}


def target_labels(uid, name):
    if name in kind_services.ROLES:
        owner, component = name, "http"
        tags = kind_services.labels(uid, name)
    else:
        require(name in DB_OWNERS, "Unknown store target")
        owner, component = DB_OWNERS[name], "database"
        tags = kind_postgres.labels(uid, owner, component)
    # A change in the deployment helpers must never silently widen a fault.
    require(tags == {"app.kubernetes.io/name": name, "app.kubernetes.io/component": component,
                     "app.kubernetes.io/part-of": NAMESPACE, "owner": owner, "lab-uid": uid},
            "Unsafe store selector")
    return tags


def namespace_opt_in(lab, uid):
    enabled = [n for n in items(lab, "namespaces")
               if n["metadata"].get("annotations", {}).get(INJECT) == "enabled"]
    ns = single(enabled, "Require opt-in on the store namespace alone")
    meta = ns["metadata"]
    require(meta["name"] == NAMESPACE and meta["uid"] == uid and not meta.get("deletionTimestamp")
            and ns["status"]["phase"] == "Active", "Invalid store namespace opt-in")


def resource(run_id, uid, name, seconds, expected, pods):
    tags = target_labels(uid, name)
    # Count label matches before narrowing by name, even for terminating pods.
    matches = [p for p in pods if tags.items() <= p["metadata"].get("labels", {}).items()]
    pod = single(matches, f"Expected exactly one pod for {name}")
    meta, spec, status = pod["metadata"], pod["spec"], pod["status"]
    require(meta["namespace"] == NAMESPACE and not meta.get("deletionTimestamp")
            and meta["name"] == expected["name"] and meta["uid"] == expected["uid"]
            and str(UUID(meta["uid"])) == meta["uid"], f"Unexpected pod identity for {name}")
    require(spec["nodeName"] == NODE and not spec.get("hostNetwork") and status["phase"] == "Running"
            and [c["status"] for c in status["conditions"] if c["type"] == "Ready"] == ["True"],
            f"Unsafe or unready pod for {name}")
    selector = {"namespaces": [NAMESPACE], "labelSelectors": tags,
                "fieldSelectors": {"metadata.name": meta["name"]}}
    return {
        "apiVersion": "chaos-mesh.org/v1alpha1", "kind": "NetworkChaos",
        "metadata": {
            "name": f"delay-{run_id}-{name}", "namespace": NAMESPACE,
            "labels": {"lab-uid": uid, "run-id": run_id, "target": name, "fault": "delay"},
            "annotations": {"expected-pod-uid": meta["uid"]},
        },
        "spec": {
            "action": "delay", "mode": "one", "direction": "to", "duration": DURATION,
            "selector": selector,
            "delay": {"latency": f"{seconds:g}s", "jitter": "0ms", "correlation": "100"},
        },
    }


def build_plan(run_id, command, uid, expected, pods):
    """Pure rendering from a trusted inventory and a separate pod observation."""
    require(re.fullmatch(rr.FIELDS["run_id"]["pattern"], run_id), "Invalid run ID")
    require(str(UUID(uid)) == uid, "Invalid namespace UID")
    space = store_space()
    require(command.space == space, "Expected the full ordered store registry")
    doses = DelayCommand(space, command.delays_ms).delays_seconds()
    require(expected.keys() == doses.keys() and len({p["uid"] for p in expected.values()}) == len(doses),
            "Expected independent identities for all store workloads")
    require(all(p["kind"] == "Pod" and p["metadata"]["namespace"] == NAMESPACE for p in pods),
            "Foreign object in store pod list")
    resources = [resource(run_id, uid, name, seconds, expected[name], pods)
                 for name, seconds in doses.items() if seconds]
    return {"run_id": run_id, "namespace_uid": uid, "command_id": command.command_id,
            "delays_ms": list(command.delays_ms), "resources": resources}


def verify_plan(candidate, run_id, command, uid, expected, pods):
    """Reject any edit, including weaker selectors or additional resources."""
    rebuilt = build_plan(run_id, command, uid, expected, pods)
    require(rr.encode(candidate) == rr.encode(rebuilt), "Delay plan changed")
    return rebuilt


def preview(context, run_id, head, opt_in):
    require(opt_in == NAMESPACE, "Explicit store opt-in required")
    with locked_lab(context, check_resources=True, existing_only=True) as lab:
        return preview_under_lock(lab, run_id, head, opt_in)


def preview_under_lock(lab, run_id, head, opt_in):
    """Use the caller's exclusive lab lock for the entire operation."""
    require(opt_in == NAMESPACE, "Explicit store opt-in required")
    manifest, receipt, _ = rr.verify(run_id, head)
    require(receipt and receipt["passed"] is True and head == receipt["stage_sha256"],
            "Expected a retained passing readiness digest")
    require(rr.source() == manifest["source"], "The trial belongs to another revision")
    command = DelayCommand(store_space(), tuple(manifest["delays_ms"]))
    uid = verify_release(lab)["store_namespace_uid"]
    namespace_opt_in(lab, uid)
    store = Store(lab, uid, manifest["source"]["commit"], None)
    expected = store.snapshot()
    plan = build_plan(run_id, command, uid, expected, items(lab, "pods", "-n", NAMESPACE))
    objects = store.objects()
    require(kind_services.inventory(objects, uid, store.revision) == expected, "Store identity changed")
    pods = [obj for obj in objects if obj["kind"] == "Pod"]
    checked = verify_plan(plan, run_id, command, uid, expected, pods)
    store.guard()
    rr.verify(run_id, head)
    namespace_opt_in(lab, uid)
    return {"preview_only": True, "readiness_sha256": head, "plan": checked,
            "plan_sha256": rr.digest(checked)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("run_id")
    parser.add_argument("--context", required=True)
    parser.add_argument("--expect", required=True, metavar="READINESS_SHA256")
    parser.add_argument("--opt-in", required=True, choices=[NAMESPACE])
    args = parser.parse_args(argv)
    try:
        with redirect_stdout(sys.stderr):
            report = preview(args.context, args.run_id, args.expect, args.opt_in)
        print(json.dumps(report, indent=2))
        return 0
    except (CheckError, OSError, ValueError, KeyError, TypeError, IndexError, AttributeError,
            subprocess.SubprocessError) as error:
        print("Preview stopped.", str(error) if isinstance(error, CheckError) else "Check run and lab state.",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
