"""Run one isolated calculation and retain both sides of the export."""
import json
import re
import subprocess
import time
from uuid import uuid4

from bootstrap_kind import CONTEXT, NAME, NODE, require
from check_readiness import check_idle
import guarded_trial as gt
import record_run as rr
from fault_discovery import worker


def manifests(data, image):
    """No API token, credentials, writable volume or access to the store namespace."""
    require(re.fullmatch(r"bfd-optimizer:[0-9a-f]{40}", image), "Use a revision-tagged build")
    task = data["task_id"]
    require(re.fullmatch(rr.FIELDS["run_id"]["pattern"], task), "Expected a new task UUID")
    ns = "bfd-opt-" + task
    labels = {"app.kubernetes.io/name": "optimizer", "task-id": task}

    def resource(kind, name, api="v1", **fields):
        meta = {"name": name, "labels": dict(labels)}
        if kind != "Namespace":
            meta["namespace"] = ns
        return dict(apiVersion=api, kind=kind, metadata=meta, **fields)

    namespace = resource("Namespace", ns)
    namespace["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] = "restricted"
    account = resource("ServiceAccount", "optimizer", automountServiceAccountToken=False)
    deny = resource("NetworkPolicy", "isolate", "networking.k8s.io/v1",
                    spec={"podSelector": {}, "policyTypes": ["Ingress", "Egress"]})
    config = resource("ConfigMap", "input", immutable=True, data={"request.json": worker.encode(data).decode()})
    container = dict(name="optimizer", image=image, imagePullPolicy="Never",
                     command=["python", "-B", "-m", "fault_discovery.worker"],
                     args=[data["mode"], "--job"], terminationMessagePath="/dev/termination-log",
                     terminationMessagePolicy="File",
                     volumeMounts=[dict(name="input", mountPath="/input", readOnly=True)],
                     resources=dict(requests={"cpu": "100m", "memory": "128Mi"},
                                    limits={"cpu": "1", "memory": "512Mi"}),
                     securityContext=dict(readOnlyRootFilesystem=True, allowPrivilegeEscalation=False,
                                          capabilities={"drop": ["ALL"]}))
    pod = dict(serviceAccountName="optimizer", automountServiceAccountToken=False,
               enableServiceLinks=False, restartPolicy="Never", containers=[container],
               securityContext=dict(runAsNonRoot=True, runAsUser=65532, runAsGroup=65532,
                                    seccompProfile={"type": "RuntimeDefault"}),
               volumes=[{"name": "input", "configMap": {"name": "input"}}])
    job = resource("Job", "choose", "batch/v1", spec=dict(
        backoffLimit=0, completions=1, parallelism=1, activeDeadlineSeconds=240,
        podReplacementPolicy="Failed", template=dict(metadata={"labels": labels}, spec=pod)))
    return [namespace, account, deny, config, job]


def build(lab, revision):
    """Always build locally, including for a control. Never accept a caller's image."""
    image = "bfd-optimizer:" + revision["commit"]
    subprocess.run(["docker", "--context", lab.context, "build", "--platform", "linux/amd64",
                    "-f", "apps/optimizer/Dockerfile", "-t", image, "."],
                   cwd=rr.ROOT, check=True, timeout=900)
    require(rr.source() == revision, "Source changed during build")
    lab.run("status")
    subprocess.run([*lab.kind, "load", "docker-image", image, "--name", NAME], check=True, timeout=300)
    return image


def _create(lab, doc):
    proc = subprocess.run([*lab.kubectl, "--context", CONTEXT, "--request-timeout=30s",
                           "create", "-f", "-", "-o", "json"], input=rr.encode(doc),
                          capture_output=True, timeout=40)
    require(proc.returncode == 0, f"Unconfirmed optimizer {doc['kind']}. Stop and inspect the namespace.")
    created = json.loads(proc.stdout)
    meta = created["metadata"]
    require(created["kind"] == doc["kind"] and meta["name"] == doc["metadata"]["name"]
            and meta.get("namespace") == doc["metadata"].get("namespace") and meta["uid"],
            "Unexpected optimizer resource identity")
    return meta["uid"]


def _collect(lab, ns, uids, image):
    deadline = time.monotonic() + 270
    while True:
        job = json.loads(lab.kube("get", "job", "choose", "-n", ns, "-o", "json"))
        require(job["metadata"]["uid"] == uids["Job"], "Optimizer Job replaced")
        status = job.get("status", {})
        conditions = {c["type"] for c in status.get("conditions", []) if c["status"] == "True"}
        require("Failed" not in conditions and not status.get("failed"), "Optimizer Job failed")
        if "Complete" in conditions:
            break
        require(time.monotonic() < deadline, "Optimizer completion unknown")
        time.sleep(2)

    namespace = json.loads(lab.kube("get", "namespace", ns, "-o", "json"))
    require(namespace["metadata"]["uid"] == uids["Namespace"], "Optimizer namespace replaced")
    pods = json.loads(lab.kube("get", "pods", "-n", ns, "-o", "json"))["items"]
    require(len(pods) == 1, "Expected exactly one optimizer pod")
    pod = pods[0]
    meta, spec, state = pod["metadata"], pod["spec"], pod["status"]
    owner, = meta["ownerReferences"]
    container, = spec["containers"]
    runtime, = state["containerStatuses"]
    require(owner["kind"] == "Job" and owner["controller"] is True and owner["uid"] == uids["Job"]
            and spec["nodeName"] == NODE and spec["serviceAccountName"] == "optimizer"
            and spec["automountServiceAccountToken"] is False and container["image"] == image
            and state["phase"] == "Succeeded" and runtime["name"] == "optimizer"
            and runtime["restartCount"] == 0 and runtime["state"]["terminated"]["exitCode"] == 0,
            "Unexpected optimizer pod or execution state")
    return runtime["state"]["terminated"]["message"].encode(), meta["uid"], runtime["imageID"]


def export(folder, raw, data, pick, space, pod_uid, image_id):
    """A missing verified.json always means stop. No path deletes the cluster copy."""
    command = worker.verify(raw, data, pick, space)
    path = rr.safe_path(folder, "response.json")
    rr.publish(path, raw)
    require(path.read_bytes() == raw, "Optimizer export changed on disk")
    gt.write(folder, "verified", dict(request_sha256=worker.digest(data), pod_uid=pod_uid,
                                     image_id=image_id, result_sha256=json.loads(raw)["sha256"],
                                     command_id=command.command_id, utc=rr.utc()))
    return command


class Optimizer:
    """One Job per decision, finished before the trial's idle-lab admission."""

    def __init__(self):
        self.revision = None
        self.image = None

    def __call__(self, lab, step, search, role):
        check_idle(lab)
        if self.image is None:
            self.revision = rr.source()
            self.image = build(lab, self.revision)
        require(rr.source() == self.revision, "Optimizer revision changed")
        mode = worker.MODES[type(search)] if role == "fault" else "client-control"
        data = worker.request(search, str(uuid4()), mode)
        docs = manifests(data, self.image)
        ns = docs[0]["metadata"]["name"]
        folder = rr.safe_path(step, "optimizer")
        folder.mkdir(parents=True, mode=0o700, exist_ok=False)
        gt.write(folder, "intent", dict(namespace=ns, request=data, image=self.image,
                                        documents_sha256=rr.digest(docs)))
        uids = {}
        for doc in docs:
            kind = doc["kind"]
            uids[kind] = _create(lab, doc)
            gt.write(folder, kind, dict(uid=uids[kind]))
        raw, pod_uid, image_id = _collect(lab, ns, uids, self.image)
        pick = search.suggest() if role == "fault" else None
        require(role != "fault" or pick is not None, "No host decision")
        space = search.order[0].space if search else worker.reference()[0]
        return export(folder, raw, data, pick, space, pod_uid, image_id)
