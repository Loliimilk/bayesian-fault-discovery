"""Observe one admitted k6 Job on this checkout's single Kind node."""
import json
import time

from bootstrap_kind import NAMESPACE, NODE, CheckError, require
from check_readiness import check_no_chaos
from kind_services import identity
import record_run as rr


def _generator(pod, doc, job_uid):
    meta, spec = pod["metadata"], pod["spec"]
    expected = doc["spec"]["template"]["spec"]
    owners = [r for r in meta.get("ownerReferences", []) if r.get("controller")]
    require(len(owners) == 1 and owners[0]["kind"] == "Job" and owners[0]["uid"] == job_uid
            and meta["namespace"] == doc["metadata"]["namespace"] and not meta.get("deletionTimestamp")
            and doc["metadata"]["labels"].items() <= meta["labels"].items(), "Unexpected generator owner")
    require(spec["nodeName"] == NODE and len(spec["containers"]) == 1 and not spec.get("initContainers")
            and not spec.get("ephemeralContainers") and spec["restartPolicy"] == "Never"
            and spec["automountServiceAccountToken"] is False, "Unexpected generator pod")
    current, wanted = spec["containers"][0], expected["containers"][0]
    require(not current.get("command") and not current.get("envFrom")
            and all(current[k] == wanted[k] for k in ("name", "image", "args", "volumeMounts", "workingDir"))
            and len(current["env"]) == 1 and current["env"][0]["name"] == "CAPTURE_ID"
            and current["env"][0]["valueFrom"]["fieldRef"]["fieldPath"] == "metadata.uid",
            "Unexpected k6 inputs")
    volumes = {v["name"]: v for v in spec["volumes"]}
    mount = volumes["scripts"]["configMap"]
    require(len(volumes) == 2 and mount["name"] == "scripts" and not mount.get("items")
            and volumes["capture"]["persistentVolumeClaim"]["claimName"] == "capture", "Wrong capture mount")
    states = pod["status"]["containerStatuses"]
    require(len(states) == 1 and states[0]["name"] == "k6" and states[0]["restartCount"] == 0,
            "Restarted generator")
    state = states[0]
    if pod["status"]["phase"] == "Running":
        require(state["ready"] and "running" in state["state"], "Generator is not ready")
    else:
        require(pod["status"]["phase"] == "Succeeded" and state["state"]["terminated"]["exitCode"] == 0,
                "Unsuccessful generator")
    return dict(uid=meta["uid"], job_uid=job_uid, node=NODE, image=current["image"],
                image_id=state["imageID"], container_id=state["containerID"])


def _other_load(pod):
    if pod["status"]["phase"] in ("Succeeded", "Failed"):
        return False
    return (pod["metadata"].get("labels", {}).get("app.kubernetes.io/name") == "store-load"
            or any(c["name"] == "k6" or "grafana/k6" in c["image"] for c in pod["spec"]["containers"]))


def _targets(pods, expected):
    active = [p for p in pods if p["metadata"]["namespace"] == NAMESPACE and p["status"]["phase"] != "Succeeded"]
    require(len(active) == len(expected) == 11, "Unexpected store pod count")
    result = {}
    for name, old in expected.items():
        matches = [p for p in active if p["metadata"]["uid"] == old["uid"]]
        require(len(matches) == 1 and matches[0]["spec"]["nodeName"] == NODE
                and identity(matches[0], name, old["image"]) == old, "Target changed during load")
        result[name] = old["uid"]
    return result


def _now():
    return time.time_ns() // 1_000_000


def candidates(pods, ns, reader_uid=None):
    own = [p for p in pods if p["metadata"]["namespace"] == ns]
    if reader_uid is not None:
        readers = [p for p in own if p["metadata"]["uid"] == reader_uid]
        require(len(readers) == 1 and readers[0]["metadata"]["name"] == "capture-reader"
                and readers[0]["status"]["phase"] == "Running"
                and not readers[0]["metadata"].get("deletionTimestamp"), "Capture reader lost")
        own.remove(readers[0])
    require(len(own) <= 1 and not any(_other_load(p) for p in pods if p["metadata"]["namespace"] != ns),
            "Duplicate or competing load generator")
    return own


def observe(lab, docs, uids, before, directory, *, watch=None):
    ns = docs[0]["metadata"]["name"]
    config = json.loads(lab.kube("get", "configmap", "scripts", "-n", ns, "-o", "json"))
    require(config["metadata"]["uid"] == uids["ConfigMap"] and config["immutable"] is True
            and config["data"] == docs[1]["data"] and not config.get("binaryData"), "Changed load inputs")
    deadline = time.monotonic() + 270
    samples, generator = [], None
    while time.monotonic() < deadline:
        tick = time.monotonic()
        start = _now()
        node_time = int(lab.docker("exec", NODE, "date", "+%s%3N"))
        local_time = _now()
        bound = max(abs(node_time - start), abs(node_time - local_time))
        pods = json.loads(lab.kube("get", "pods", "-A", "-o", "json"))["items"]
        own = candidates(pods, ns, watch.reader_uid if watch else None)
        if not own or own[0]["status"]["phase"] == "Pending":
            require(generator is None, "Generator disappeared")
            time.sleep(1)
            continue
        pod = own[0]
        observed = _generator(pod, docs[-1], uids["Job"])
        require(generator is None or generator == observed, "Generator was replaced")
        generator = observed
        if pod["status"]["phase"] == "Succeeded":
            require(watch is None or watch.started, "Load start unconfirmed")
            job = json.loads(lab.kube("get", "job", "store-load", "-n", ns, "-o", "json"))
            require(job["metadata"]["uid"] == uids["Job"] and not job["metadata"].get("deletionTimestamp")
                    and not job["status"].get("failed"), "Job changed or failed")
            if job["status"].get("succeeded") == 1 and any(
                    c["type"] == "Complete" and c["status"] == "True" for c in job["status"].get("conditions", [])):
                return samples, {**generator, "exit_code": 0}
            time.sleep(1)
            continue
        targets = _targets(pods, before["targets"])
        check_no_chaos(lab)
        if watch is not None:
            if not watch.started:
                if not watch.confirm(generator):
                    time.sleep(1)
                    continue
                if watch.session:
                    samples = watch.expose(generator)
                    continue
                # The reader call is outside the clock-bounded observation.
                continue
            if watch.session:
                time.sleep(1)
                continue
        end = _now()
        require(abs(end - start - (time.monotonic() - tick) * 1000) <= 5, "Controller clock discontinuity")
        sample = dict(before_ms=start, after_ms=end, monotonic_ms=int(tick * 1000), clock_bound_ms=bound,
                      node_time_ms=node_time, local_time_ms=local_time, node=NODE, target_uids=targets, generator_uid=generator["uid"],
                      generator_count=1, chaos_absent=True)
        rr.publish(directory / f"sample-{len(samples):03d}.json", rr.encode(sample))
        samples.append(sample)
        time.sleep(max(0, tick + 5 - time.monotonic()))
    raise CheckError("Job completion unconfirmed. Keep the Job and capture claim.")
