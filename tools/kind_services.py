"""Render and validate the six store services in the private Kind namespace."""
from bootstrap_kind import NAMESPACE, require
from check_stack import TARGETS, UPSTREAM
from kind_db_checks import owned_by, single, topology
from kind_postgres import HOSTS, IMAGE
from local_env import REGISTRY


ROLES = tuple(t["name"] for t in REGISTRY["targets"] if t["role"] == "http")
HTTP = REGISTRY["interfaces"]["http"]
require(ROLES == ("gateway", *HOSTS) and HTTP["port"] == 8080 and HTTP["management_port"] == 9090,
        "Expected the store-11-v1 HTTP contract")


def labels(uid, name):
    return {"app.kubernetes.io/name": name, "app.kubernetes.io/component": "http",
            "app.kubernetes.io/part-of": NAMESPACE, "owner": name, "lab-uid": uid}


def environment(name):
    env = {peer.upper() + "_HOST": peer for peer in UPSTREAM.get(name, ())}
    if name != "gateway":
        env.update(PGHOST=HOSTS[name], PGDATABASE=name)
    return [{"name": key, "value": value} for key, value in env.items()]


def service(uid, name):
    tags = labels(uid, name)
    return {"apiVersion": "v1", "kind": "Service",
            "metadata": {"name": name, "namespace": NAMESPACE, "labels": tags},
            "spec": {"type": "ClusterIP", "selector": tags, "ports": [
                {"name": "http", "port": 8080, "targetPort": 8080, "protocol": "TCP"}]}}


def probe(key):
    return {"httpGet": {"path": HTTP[key], "port": 9090}, "periodSeconds": 5, "timeoutSeconds": 4}


def deployment(uid, name, revision):
    tags = labels(uid, name)
    container = {
        "name": name, "image": f"bfd-{name}:{revision}", "imagePullPolicy": "Never",
        "env": environment(name),
        "ports": [{"name": "http", "containerPort": 8080}, {"name": "management", "containerPort": 9090}],
        "readinessProbe": probe("readiness"), "livenessProbe": probe("liveness"),
        "startupProbe": {**probe("liveness"), "failureThreshold": 30},
        "resources": {"requests": {"cpu": "50m", "memory": "64Mi"},
                      "limits": {"cpu": "500m", "memory": "256Mi"}},
        "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                            "runAsNonRoot": True, "capabilities": {"drop": ["ALL"]},
                            "seccompProfile": {"type": "RuntimeDefault"}}}
    spec = {"containers": [container], "enableServiceLinks": False, "automountServiceAccountToken": False,
            "dnsConfig": {"options": [{"name": "timeout", "value": "1"}, {"name": "attempts", "value": "1"}]}}
    if name != "gateway":
        spec["volumes"] = [{"name": "login", "secret": {"secretName": HOSTS[name] + "-app"}}]
        container["volumeMounts"] = [{"name": "login", "mountPath": f"/run/secrets/{name}_app",
                                      "subPath": "password", "readOnly": True}]
    return {"apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"name": name, "namespace": NAMESPACE, "labels": tags},
            "spec": {"replicas": 1, "strategy": {"type": "Recreate"}, "selector": {"matchLabels": tags},
                     "template": {"metadata": {"labels": tags}, "spec": spec}}}


def manifests(uid, revision):
    # Publish internal DNS before starting any clients.
    return [service(uid, n) for n in ROLES] + [deployment(uid, n, revision) for n in ROLES]


def check_pod(spec, desired, name):
    actual = single(spec["containers"], f"Expected one container for {name}")
    expected = desired["containers"][0]
    require(not any(spec.get(k) for k in ("hostNetwork", "hostPID", "hostIPC", "initContainers",
                                          "ephemeralContainers", "hostAliases"))
            and spec.get("automountServiceAccountToken") is False and spec.get("enableServiceLinks") is False
            and not any(actual.get(k) for k in ("envFrom", "command", "args"))
            and not actual["securityContext"].get("privileged")
            and not any(p.get("hostPort") for p in actual["ports"]), f"Unexpected host or process access: {name}")
    for key in ("image", "name", "env", "imagePullPolicy", "resources", "securityContext"):
        require(actual[key] == expected[key], f"Unexpected {key} for {name}")
    for key in ("livenessProbe", "readinessProbe", "startupProbe"):
        check = actual[key]["httpGet"]
        require(check["path"] == expected[key]["httpGet"]["path"] and check["port"] == 9090
                and not check.get("host"), f"Wrong {key} for {name}")
    require(actual.get("volumeMounts", []) == expected.get("volumeMounts", []), f"Unexpected mount for {name}")
    volumes = spec.get("volumes", [])
    if name == "gateway":
        require(not volumes, "Gateway cannot mount credentials")
    else:
        volume = single(volumes, f"Unexpected volumes for {name}")
        require(volume["name"] == "login" and volume["secret"]["secretName"] == HOSTS[name] + "-app"
                and not volume["secret"].get("items"), f"Unexpected secret for {name}")


def identity(pod, name, image):
    meta, status = pod["metadata"], pod["status"]
    runtime = single(status["containerStatuses"], f"Unexpected container count for {name}")
    require(meta["uid"] and not meta.get("deletionTimestamp") and status["phase"] == "Running"
            and runtime["name"] == ("postgres" if name in HOSTS.values() else name)
            and runtime["ready"] and runtime["imageID"] and runtime["containerID"]
            and any(c["type"] == "Ready" and c["status"] == "True" for c in status["conditions"]),
            f"Target {name} is not ready")
    return {"name": meta["name"], "uid": meta["uid"], "image": image, "image_id": runtime["imageID"],
            "container_id": runtime["containerID"], "restarts": runtime["restartCount"]}


def inventory(items, uid, revision):
    databases = topology(items, uid)

    def objects(kind):
        return [o for o in items if o["kind"] == kind]

    def named(kind, name):
        return single([o for o in objects(kind) if o["metadata"]["name"] == name], f"Missing {kind} {name}")

    require(all(o["metadata"]["namespace"] == NAMESPACE for o in items), "Foreign namespace")
    for kind, names in (("Deployment", ROLES), ("Service", TARGETS), ("StatefulSet", HOSTS.values())):
        require(sorted(o["metadata"]["name"] for o in objects(kind)) == sorted(names), f"Unexpected {kind} set")
    require(not objects("Ingress"), "Unexpected Ingress")
    result = {}
    for owner, host in HOSTS.items():
        pod = named("Pod", host + "-0")
        require(pod["metadata"]["uid"] == databases[owner]["pod"], "Database UID mismatch")
        result[host] = identity(pod, host, IMAGE)
    for name in ROLES:
        tags = labels(uid, name)
        svc, dep = named("Service", name), named("Deployment", name)
        spec = svc["spec"]
        require(spec["selector"] == tags and spec["type"] == "ClusterIP"
                and spec.get("clusterIP") not in (None, "", "None") and not spec.get("externalIPs")
                and not spec.get("publishNotReadyAddresses") and spec["ports"] == service(uid, name)["spec"]["ports"],
                f"Unexpected routing for {name}")
        require(dep["spec"]["replicas"] == dep["status"].get("readyReplicas") == 1
                and dep["spec"]["selector"]["matchLabels"] == tags and not dep["metadata"].get("deletionTimestamp"),
                f"Deployment not ready: {name}")
        pod = single([p for p in objects("Pod") if tags.items() <= p["metadata"]["labels"].items()],
                     f"Expected one pod for {name}")
        rs = single([r for r in objects("ReplicaSet") if owned_by(pod, r)], f"Unexpected replica set for {name}")
        require(owned_by(rs, dep), f"Unexpected controller for {name}")
        desired = deployment(uid, name, revision)["spec"]["template"]["spec"]
        check_pod(dep["spec"]["template"]["spec"], desired, name)
        check_pod(pod["spec"], desired, name)
        result[name] = identity(pod, name, desired["containers"][0]["image"])
        parts = [s for s in objects("EndpointSlice")
                 if s["metadata"]["labels"].get("kubernetes.io/service-name") == name]
        endpoint = single([e for part in parts for e in part["endpoints"]], f"Ambiguous endpoint for {name}")
        require(all(owned_by(part, svc) and len(part["ports"]) == 1
                    and part["ports"][0]["port"] == 8080 and part["ports"][0]["protocol"] == "TCP"
                    for part in parts)
                and endpoint["targetRef"]["kind"] == "Pod" and endpoint["targetRef"]["uid"] == result[name]["uid"]
                and endpoint["addresses"] == [pod["status"]["podIP"]] and endpoint["conditions"]["ready"]
                and not endpoint["conditions"].get("terminating"), f"Wrong endpoint for {name}")
    active = [p["metadata"]["uid"] for p in objects("Pod") if p["status"]["phase"] != "Succeeded"]
    require(len(set(active)) == len(active) == 11 and set(active) == {row["uid"] for row in result.values()},
            "Unexpected active pods")
    return result
