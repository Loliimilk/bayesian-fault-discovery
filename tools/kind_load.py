"""Preview, observe or replay one no-fault k6 Job for an admitted store trial."""
import argparse
from hashlib import sha256
import json
import subprocess

from bootstrap_kind import CONTEXT, CheckError, locked_lab, require
from check_readiness import verify_store
from kind_store import Store
import load_evidence
import record_run as rr


def manifests(plan, script):
    """Render a fresh namespace, immutable inputs, retained output claim and one Job."""
    require(plan["delays_ms"] == [0] * 11, "Only a zero-delay control is supported")
    return _documents(plan, script)


def _documents(plan, script):
    run_id = plan["run_id"]
    require(sha256(script).hexdigest() == plan["generator"]["sha256"], "Unexpected k6 script")
    namespace = "bfd-load-" + run_id
    labels = {"app.kubernetes.io/name": "store-load", "run-id": run_id}

    def resource(kind, name, **fields):
        meta = {"name": name, "labels": labels}
        if kind != "Namespace":
            meta["namespace"] = namespace
        return {"apiVersion": "batch/v1" if kind == "Job" else "v1", "kind": kind, "metadata": meta, **fields}

    config = resource("ConfigMap", "scripts", immutable=True,
                      data={"store.js": script.decode(), "run.json": rr.encode(plan).decode()})
    claim = resource("PersistentVolumeClaim", "capture", spec={
        "accessModes": ["ReadWriteOnce"], "storageClassName": "standard",
        "resources": {"requests": {"storage": "256Mi"}},
    })
    container = {
        "name": "k6", "image": plan["configured"]["k6_image"], "imagePullPolicy": "IfNotPresent",
        "workingDir": "/results",
        "env": [{"name": "CAPTURE_ID", "valueFrom": {"fieldRef": {"fieldPath": "metadata.uid"}}}],
        "args": ["run", "--quiet", "--no-usage-report", "--address=", "--log-format=raw",
                 "--console-output=$(CAPTURE_ID).events.jsonl", "--out=json=$(CAPTURE_ID).metrics.jsonl",
                 "-e", "CAPTURE_ID=$(CAPTURE_ID)", "/scripts/store.js"],
        "resources": {"requests": {"cpu": "250m", "memory": "256Mi"},
                      "limits": {"cpu": "1", "memory": "512Mi"}},
        "securityContext": {"readOnlyRootFilesystem": True, "allowPrivilegeEscalation": False,
                            "capabilities": {"drop": ["ALL"]}},
        "volumeMounts": [{"name": "scripts", "mountPath": "/scripts", "readOnly": True},
                         {"name": "capture", "mountPath": "/results"}],
    }
    pod = {"restartPolicy": "Never", "automountServiceAccountToken": False, "enableServiceLinks": False,
           "securityContext": {"runAsNonRoot": True, "runAsUser": 12345, "runAsGroup": 12345,
                               "fsGroup": 12345, "seccompProfile": {"type": "RuntimeDefault"}},
           "containers": [container], "volumes": [
               {"name": "scripts", "configMap": {"name": "scripts"}},
               {"name": "capture", "persistentVolumeClaim": {"claimName": "capture"}}]}
    job = resource("Job", "store-load", spec={
        "parallelism": 1, "completions": 1, "backoffLimit": 0, "activeDeadlineSeconds": 240,
        "podReplacementPolicy": "Failed", "template": {"metadata": {"labels": labels}, "spec": pod},
    })
    return [resource("Namespace", namespace), config, claim, job]


def render(run_id):
    plan, receipt, head = rr.verify(run_id)
    script = rr.safe_path(rr.directory(run_id), "inputs/" + plan["generator"]["script"]).read_bytes()
    return plan, receipt, head, manifests(plan, script)


def create(lab, uid, before, plan, head, docs, *, before_job=None):
    run_id = plan["run_id"]
    # Never retry a submission whose outcome may be unknown.
    directory = rr.safe_path(rr.ROOT, "runs/load/" + run_id)
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    rr.publish(directory / "intent.json", rr.encode({
        "run_id": run_id, "utc": rr.utc(), "namespace_uid": uid, "readiness_sha256": head,
        "resources_sha256": rr.digest(docs), "namespace": docs[0]["metadata"]["name"],
    }))
    rr.publish(directory / "initial.json", rr.encode({
        key: before[key] for key in ("node", "engine", "targets", "bindings", "monitor")
    }))
    for obj in docs:
        if obj["kind"] == "Job" and before_job is not None:
            before_job(directory)
        proc = subprocess.run([*lab.kubectl, "--context", CONTEXT, "--request-timeout=30s",
                               "create", "-f", "-", "-o", "json"], input=rr.encode(obj),
                              capture_output=True, timeout=40)
        require(proc.returncode == 0, f"Unconfirmed {obj['kind']} creation. Inspect the lab before proceeding.")
        meta = json.loads(proc.stdout)["metadata"]
        require(meta["name"] == obj["metadata"]["name"] and meta["uid"], "Unexpected resource identity")
        rr.publish(directory / (obj["kind"] + ".json"), rr.encode({"name": meta["name"], "uid": meta["uid"]}))
    return directory


def submit(run_id, context):
    with locked_lab(context, check_resources=True, existing_only=True) as lab:
        uid = lab.run("status")
        plan, receipt, head, docs = render(run_id)
        require(receipt and receipt["passed"], "A successful readiness record is required")
        require(rr.source() == plan["source"], "The trial belongs to another checkout revision")
        store = Store(lab, uid, plan["source"]["commit"], None)
        before = verify_store(store)
        rr.verify(run_id, head)
        store.guard()
        directory = create(lab, uid, before, plan, head, docs)
        print("Job submission acknowledged. Observing store-load in", docs[0]["metadata"]["name"], flush=True)
        return load_evidence.collect(store, before, plan, head, docs, directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="action", required=True)
    modes.add_parser("plan").add_argument("run_id")
    replay = modes.add_parser("verify")
    replay.add_argument("run_id")
    replay.add_argument("--expect", required=True)
    start = modes.add_parser("submit")
    start.add_argument("run_id")
    start.add_argument("--context", required=True)
    start.add_argument("--confirm", choices=["create-test-orders"], required=True)
    args = parser.parse_args()
    try:
        if args.action == "plan":
            docs = render(args.run_id)[-1]
            docs[-1]["spec"]["suspend"] = True
            print(json.dumps(docs, indent=2))
            return 0
        if args.action == "verify":
            plan, receipt, head, docs = render(args.run_id)
            require(receipt and receipt["passed"], "Readiness receipt missing")
            directory = rr.safe_path(rr.ROOT, "runs/load/" + args.run_id)
            result = load_evidence.verify(directory, plan, head, docs, args.expect)
        else:
            result = submit(args.run_id, args.context)
        print(json.dumps(result, indent=2))
        if (not result["score"]["control_client_pass"] or result["telemetry_problems"]
                or not result["journals"]["settled"]):
            print("Archive verified. Control blocked. Preserve the Job and claim for review.")
            return 2
        return 0
    except CheckError as error:
        print("Stopped.", error)
    except (OSError, KeyError, IndexError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError):
        print("Stopped. Inspect the trial archive, submission intent and namespace. Do not resubmit.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
