"""Plan, install or verify Chaos Mesh only in the owned single-node Kind lab."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import subprocess

from bootstrap_kind import CONTEXT, NAME, NAMESPACE, NODE, CheckError, locked_lab, require
import chaos_chart as chart
from chaos_chart import CONTROLLER, DAEMON, IMAGES, RELEASE, SPACE
from check_readiness import check_idle
from kind_databases import clean_revision
from network_state import POD_NETWORK, idle_network


NETWORK = "networkchaos.chaos-mesh.org"
INJECT = "chaos-mesh.org/inject"
# Container runtimes can report the image configuration ID instead of the manifest.
CONFIG_IDS = {
    CONTROLLER: "sha256:cbd89864ae6980e3695d156d1e8ca3c394a7a048fbfa765a2b3841fb7ee854f5",
    DAEMON: "sha256:ab466a5b525c224436332fdc57086e5fe88b54654b380efbdf0919361d6ea3f5",
}


def plan():
    return {
        "cluster": NAME, "kubernetes_context": CONTEXT, "node": NODE,
        "release": RELEASE, "namespace": SPACE, "chart_version": chart.VERSION,
        "chart_url": chart.URL, "chart_sha256": chart.CHART_SHA, "values_sha256": chart.VALUES_SHA,
        "images": IMAGES, "runtime": "containerd", "socket": "/run/containerd/containerd.sock",
        "cluster_scoped": True, "privileged_daemon": True, "host_pid": True,
        "namespace_filter": True, "namespace_opt_ins_created": [],
        "dashboard_workload": False, "dashboard_rbac": True, "experiments_created": [],
    }


def items(lab, resource, *flags):
    rows = json.loads(lab.kube("get", resource, *flags, "-o", "json"))["items"]
    require(isinstance(rows, list), "Invalid inventory for " + resource)
    return rows


def namespaces(lab, installing):
    names = set()
    for obj in items(lab, "namespaces"):
        meta = obj["metadata"]
        name = meta["name"]
        names.add(name)
        if meta.get("annotations", {}).get(INJECT) == "enabled":
            require(not installing and name == NAMESPACE, "Unexpected namespace opt-in: " + name)
    require(NAMESPACE in names, "Missing store namespace")
    if installing:
        allowed = {"default", "kube-public", "kube-system", "kube-node-lease", "local-path-storage",
                   NAMESPACE, "bfd-monitoring"}
        require(names <= allowed, "Expected a fresh dedicated lab without other namespaces or earlier trials")
    else:
        require(SPACE in names, "Missing Chaos Mesh namespace")


def preflight(lab):
    uid = lab.run("status")
    revision = clean_revision()
    resources = chart.render()
    check_idle(lab)
    namespaces(lab, installing=True)
    for pod in items(lab, "pods", "-A"):
        meta = pod["metadata"]
        if meta["namespace"] in ("kube-system", "local-path-storage"):
            continue
        require(meta["namespace"] in (NAMESPACE, "bfd-monitoring") and meta.get("labels", {}).get("lab-uid") == uid,
                "Unrelated workload in the dedicated lab")
    require(not any(c["metadata"]["name"].endswith(".chaos-mesh.org") for c in items(lab, "crds")),
            "Existing Chaos Mesh CRDs. Refusing adoption")
    for kind in ("clusterroles", "clusterrolebindings", "mutatingwebhookconfigurations",
                 "validatingwebhookconfigurations"):
        require(not any(obj["metadata"]["name"].startswith(RELEASE + "-") for obj in items(lab, kind)),
                "Existing Chaos Mesh cluster resources")
    data = dict(plan(), docker_context=lab.context, store_namespace_uid=uid,
                revision=revision, resources=resources)
    data["plan_sha256"] = sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    return data


def controller_uid(obj):
    owners = [o for o in obj["metadata"]["ownerReferences"] if o.get("controller")]
    require(len(owners) == 1 and owners[0]["uid"], "Expected one workload owner")
    return owners[0]["uid"]


def check_spec(name, spec):
    containers = spec["containers"]
    require(len(containers) == 1 and not spec.get("initContainers") and not spec.get("ephemeralContainers")
            and containers[0]["image"] == IMAGES[name] and spec["serviceAccountName"] == name,
            "Unexpected containers or service account for " + name)
    container = containers[0]
    if name == CONTROLLER:
        for key in ("CLUSTER_SCOPED", "ENABLE_FILTER_NAMESPACE"):
            values = [e.get("value") for e in container["env"] if e["name"] == key]
            require(values == ["true"], "Unexpected controller setting: " + key)
    else:
        args = container["command"]
        for flag, value in (("--runtime", "containerd"), ("--runtime-socket-path", "/host-run/containerd.sock")):
            require(args.count(flag) == 1 and args[args.index(flag) + 1] == value, "Invalid runtime or socket")
        require(spec["hostPID"] is True and container["securityContext"]["privileged"] is True,
                "Unexpected daemon privileges")
        require(any(v["name"] == "socket-path" and v["hostPath"]["path"] == "/run/containerd"
                    for v in spec["volumes"]) and any(m["name"] == "socket-path" and m["mountPath"] == "/host-run"
                    for m in container["volumeMounts"]), "Unexpected socket mount")


def workload(lab, kind, name):
    obj = json.loads(lab.kube("get", kind, name, "-n", SPACE, "-o", "json"))
    meta, status = obj["metadata"], obj["status"]
    annotations = meta["annotations"]
    require(meta["name"] == name and meta["namespace"] == SPACE and meta["uid"]
            and not meta.get("deletionTimestamp") and status["observedGeneration"] == meta["generation"]
            and annotations["meta.helm.sh/release-name"] == RELEASE
            and annotations["meta.helm.sh/release-namespace"] == SPACE, "Unexpected release or generation")
    if name == CONTROLLER:
        fields = ("replicas", "updatedReplicas", "readyReplicas", "availableReplicas")
        require(obj["spec"]["replicas"] == 1, "Expected one controller")
    else:
        fields = ("desiredNumberScheduled", "currentNumberScheduled", "updatedNumberScheduled",
                  "numberReady", "numberAvailable")
        require(status["numberMisscheduled"] == 0, "Misscheduled daemon")
    require(all(status.get(field) == 1 for field in fields), "Incomplete rollout for " + name)
    check_spec(name, obj["spec"]["template"]["spec"])
    return meta["uid"]


def pods(lab):
    manager = workload(lab, "deployment", CONTROLLER)
    daemon = workload(lab, "daemonset", DAEMON)
    replicas = [rs["metadata"]["uid"] for rs in items(lab, "replicasets", "-n", SPACE)
                if rs["spec"]["replicas"] == 1 and controller_uid(rs) == manager]
    require(len(replicas) == 1, "Expected one active controller ReplicaSet")
    owners = {replicas[0]: CONTROLLER, daemon: DAEMON}
    found = {}
    for pod in items(lab, "pods", "-n", SPACE):
        name = owners.get(controller_uid(pod))
        meta, spec, status = pod["metadata"], pod["spec"], pod["status"]
        require(name and name not in found and meta["uid"] and not meta.get("deletionTimestamp")
                and spec["nodeName"] == NODE and status["phase"] == "Running"
                and any(c["type"] == "Ready" and c["status"] == "True" for c in status["conditions"]),
                "Unexpected or unready Chaos Mesh pod")
        check_spec(name, spec)
        container, = status["containerStatuses"]
        image_id = container["imageID"].split("@")[-1]
        require(container["ready"] and "running" in container["state"]
                and image_id in (IMAGES[name].split("@")[1], CONFIG_IDS[name]), "Unexpected runtime image")
        found[name] = {"pod_uid": meta["uid"], "image_id": image_id, "restarts": container["restartCount"]}
    require(found.keys() == IMAGES.keys(), "Missing controller or daemon")
    return found


def verify_release(lab):
    uid = lab.run("status")
    namespaces(lab, installing=False)
    releases = json.loads(chart.helm(["list", "--output", "json"], lab=lab))
    require(len(releases) == 1 and releases[0]["name"] == RELEASE and releases[0]["status"] == "deployed"
            and releases[0]["chart"] == RELEASE + "-" + chart.VERSION, "Unexpected Helm release")
    crds = [obj for obj in items(lab, "crds") if obj["metadata"]["name"].endswith(".chaos-mesh.org")]
    names = {obj["metadata"]["name"] for obj in crds}
    require(names == chart.CRDS, "Unexpected Chaos Mesh CRDs")
    for obj in crds:
        require(not obj["metadata"].get("deletionTimestamp")
                and any(c["type"] == "Established" and c["status"] == "True"
                        for c in obj["status"]["conditions"]), "Unestablished Chaos Mesh CRD")
        if obj["metadata"]["name"] in (NETWORK, POD_NETWORK):
            require(any(v["name"] == "v1alpha1" and v["served"] for v in obj["spec"]["versions"]),
                    "Expected the v1alpha1 network API")
    running = pods(lab)
    check_idle(lab)
    require(not items(lab, NETWORK, "-A"), "Network experiment exists")
    states = items(lab, POD_NETWORK, "-A")
    idle_network(lab, states)
    require(lab.run("status") == uid, "Lab changed during verification")
    return dict(plan(), store_namespace_uid=uid, pods=running, established_crds=len(names),
                network_chaos=0, pod_network_chaos=len(states))


def install(lab, confirm):
    data = preflight(lab)
    require(confirm == data["plan_sha256"], "Plan changed. Review a new preflight before installation")
    print(json.dumps(data, indent=2), flush=True)
    chart.checked(chart.CHART, chart.CHART_SHA)
    chart.checked(chart.VALUES, chart.VALUES_SHA)
    chart.helm(["install", RELEASE, str(chart.CHART), "--values", str(chart.VALUES), "--create-namespace",
                "--wait=watcher", "--timeout", "5m"], lab=lab, timeout=360)
    result = verify_release(lab)
    require(result["store_namespace_uid"] == data["store_namespace_uid"], "Lab changed during install")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="action", required=True)
    modes.add_parser("plan")
    modes.add_parser("prepare").add_argument("--from-file", type=Path)
    for action in ("preflight", "install", "verify"):
        sub = modes.add_parser(action)
        sub.add_argument("--context", required=True)
        if action == "install":
            sub.add_argument("--confirm", required=True, metavar="PLAN_SHA256")
    args = parser.parse_args(argv)
    try:
        if args.action == "plan":
            result = plan()
        elif args.action == "prepare":
            result = dict(plan(), resources=chart.setup(args.from_file))
        else:
            with locked_lab(args.context, check_resources=True, existing_only=True) as lab:
                if args.action == "install":
                    result = install(lab, args.confirm)
                else:
                    result = preflight(lab) if args.action == "preflight" else verify_release(lab)
        print(json.dumps(result, indent=2))
        return 0
    except CheckError as error:
        print("Stopped.", error)
    except (OSError, KeyError, TypeError, IndexError, ValueError, AttributeError, subprocess.SubprocessError):
        print("Stopped. Inspect chart, lab and release state. No automatic cleanup.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
