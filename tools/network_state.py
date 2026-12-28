"""Match Chaos Mesh 2.8.10 network state to the exact store pods."""
import json

from bootstrap_kind import NAMESPACE, NODE, require
import kind_postgres
import kind_services


POD_NETWORK = "podnetworkchaos.chaos-mesh.org"
FLAGS = {"Selected": "True", "AllInjected": "True", "AllRecovered": "False", "Paused": "False"}


def owner(row, owners):
    meta = row["metadata"]
    name = meta["name"]
    refs = meta.get("ownerReferences", [])
    require(meta["namespace"] == NAMESPACE and name in owners and meta["uid"]
            and not meta.get("deletionTimestamp") and len(refs) == 1
            and refs[0]["kind"] == "Pod" and refs[0]["name"] == name and refs[0]["uid"] == owners[name],
            "Unverified PodNetworkChaos owner")
    return name


def synced(row):
    generation = row["metadata"]["generation"]
    status = row.get("status", {})
    return (type(generation) is int and generation > 0 and not status.get("failedMessage")
            and type(status.get("observedGeneration")) is int and status["observedGeneration"] == generation)


def empty(row):
    # The controller clears the rules. The pod can still own the object.
    return synced(row) and all(k in ("tcs", "ipsets", "iptables") and v == [] for k, v in row["spec"].items())


def idle_network(lab, rows):
    require(isinstance(rows, list), "Missing PodNetworkChaos list")
    if not rows:
        return
    require(all(r.get("spec") is not None and empty(r) for r in rows), "Network rules or pending sync")
    uid = lab.namespace("get")
    pods = json.loads(lab.kube("get", "pods", "-n", NAMESPACE, "-o", "json"))["items"]
    tags = [kind_services.labels(uid, name) for name in kind_services.ROLES]
    tags += [kind_postgres.labels(uid, key, "database") for key in kind_postgres.HOSTS]
    owners = {}
    for pod in pods:
        meta = pod["metadata"]
        if (meta["namespace"] == NAMESPACE and not meta.get("deletionTimestamp")
                and pod["spec"].get("nodeName") == NODE and not pod["spec"].get("hostNetwork")
                and any(t.items() <= meta.get("labels", {}).items() for t in tags)):
            owners[meta["name"]] = meta["uid"]
    require(len({owner(r, owners) for r in rows}) == len(rows), "Repeated network state")


def owned(row, request, uid):
    meta, wanted = row["metadata"], request["metadata"]
    return (meta.get("uid") == uid and bool(uid) and meta["namespace"] == NAMESPACE
            and meta["name"] == wanted["name"] and wanted["labels"].items() <= meta.get("labels", {}).items()
            and wanted["annotations"].items() <= meta.get("annotations", {}).items())


def injected(row, request, state):
    """Require one injection record and its matching, acknowledged traffic rule."""
    status = row.get("status", {})
    experiment = status.get("experiment", {})
    records = experiment.get("containerRecords", [])
    target = request["spec"]["selector"]["fieldSelectors"]["metadata.name"]
    key = NAMESPACE + "/" + target
    conditions = status.get("conditions", [])
    if not all([c["status"] for c in conditions if c["type"] == k] == [v] for k, v in FLAGS.items()):
        return False
    if (experiment.get("desiredPhase") != "Run" or len(records) != 1 or state is None
            or not synced(state) or status.get("instances") != {key: state["metadata"]["generation"]}):
        return False
    record = records[0]
    rule = {"type": "netem", "source": NAMESPACE + "/" + request["metadata"]["name"],
            "delay": request["spec"]["delay"]}
    return (record["id"] == key and record["phase"] == "Injected" and record["selectorKey"] == "."
            and record["injectedCount"] == 1 and record["recoveredCount"] == 0
            and state["spec"] == {"tcs": [rule]})
