"""Validate a stable Kubernetes database map and the five probe reports."""
import json
from uuid import UUID

from bootstrap_kind import NAMESPACE, require
from kind_postgres import HOSTS, IMAGE, labels
from local_env import ROOT


def single(items, message):
    require(len(items) == 1, message)
    return items[0]


def owned_by(obj, parent):
    return any(ref.get("controller") and ref["uid"] == parent["metadata"]["uid"]
               for ref in obj["metadata"].get("ownerReferences", []))


def topology(objects, uid):
    result = {}
    for owner, host in HOSTS.items():
        tags = labels(uid, owner, "database")
        name = host + "-0"
        claim = "data-" + name

        def get(kind, expected):
            obj = single([o for o in objects if o["kind"] == kind and o["metadata"]["name"] == expected],
                         f"Expected one {kind} for {host}")
            meta = obj["metadata"]
            require(meta["namespace"] == NAMESPACE and not meta.get("deletionTimestamp")
                    and tags.items() <= meta["labels"].items(), f"Unexpected {kind} identity for {host}")
            return obj

        sts, svc = get("StatefulSet", host), get("Service", host)
        pod, pvc = get("Pod", name), get("PersistentVolumeClaim", claim)
        s = sts["spec"]
        require(s["replicas"] == 1 and s["serviceName"] == host and s["selector"]["matchLabels"] == tags
                and sts.get("status", {}).get("readyReplicas") == 1, f"{host} set is not ready")
        service = svc["spec"]
        port = single(service["ports"], "Unexpected PostgreSQL ports")
        require(service["selector"] == tags and service["type"] == "ClusterIP"
                and service["clusterIP"] == "None" and not service.get("externalIPs")
                and not service.get("publishNotReadyAddresses") and not port.get("nodePort")
                and port["port"] == port["targetPort"] == 5432 and port["protocol"] == "TCP",
                f"Unexpected service exposure for {host}")
        for obj in objects:
            if obj["kind"] == "Service" and obj["metadata"]["name"] != host:
                selector = obj["spec"].get("selector")
                require(not selector or not selector.items() <= pod["metadata"]["labels"].items(),
                        f"Additional service selects {host}")

        selected = [o for o in objects if o["kind"] == "Pod"
                    and tags.items() <= o["metadata"]["labels"].items()]
        require(len(selected) == 1 and owned_by(pod, sts), f"Unexpected pod selection for {host}")
        spec = pod["spec"]
        container = single(spec["containers"], "Unexpected database sidecar")
        require(container["image"] == IMAGE and not spec.get("hostNetwork")
                and not any(p.get("hostPort") for p in container.get("ports", []))
                and any(c["type"] == "Ready" and c["status"] == "True"
                        for c in pod.get("status", {}).get("conditions", [])), f"Invalid pod for {host}")
        require(any(m["name"] == "data" and m["mountPath"] == "/var/lib/postgresql/data"
                    for m in container["volumeMounts"]), f"Missing data mount for {host}")
        require(pvc.get("status", {}).get("phase") == "Bound" and pvc["spec"].get("volumeName")
                and any(v["name"] == "data" and v.get("persistentVolumeClaim", {}).get("claimName") == claim
                        for v in spec["volumes"]), f"Unexpected storage for {host}")

        slices = [o for o in objects if o["kind"] == "EndpointSlice"
                  and o["metadata"]["labels"].get("kubernetes.io/service-name") == host]
        endpoint = single([e for part in slices for e in part["endpoints"]], f"Ambiguous DNS for {host}")
        target = endpoint["targetRef"]
        require(all(owned_by(part, svc) for part in slices) and target["kind"] == "Pod"
                and target["uid"] == pod["metadata"]["uid"] and target["name"] == name
                and endpoint["addresses"] == [pod["status"]["podIP"]]
                and endpoint["conditions"].get("ready") is True
                and not endpoint["conditions"].get("terminating"), f"Wrong endpoint for {host}")
        result[owner] = {"pod": pod["metadata"]["uid"], "pvc": pvc["metadata"]["uid"],
                         "volume": pvc["spec"]["volumeName"], "set": sts["metadata"]["uid"],
                         "service": svc["metadata"]["uid"]}
    for field in ("pod", "pvc", "volume"):
        require(len({row[field] for row in result.values()}) == 5, "Shared database identity or volume")
    return result


def matrix(reports):
    require(reports.keys() == HOSTS.keys(), "Incomplete access matrix")
    manifest = json.loads((ROOT / "apps/store/seed/manifest.json").read_bytes())
    counts = {name: entry["rows"] for name, entry in manifest["owners"].items()}
    counts["inventory"]["product_ids"] = counts["catalog"]["products"]
    ids = set()
    for owner, row in reports.items():
        require(row["owner"] == owner and row["denied"] == 4 and row["rows"] == counts[owner]
                and sorted(row["rejected_databases"]) == sorted(HOSTS.keys() - {owner})
                and row["instances"] == {owner: row["versions"]["1"]}
                and set(row["versions"]) == {"1", "2"} and row["server"] // 10000 == 16,
                f"Invalid database probe for {owner}")
        ids.update(UUID(value) for value in row["versions"].values())
    require(len(ids) == 10, "Reused migration identity")


def replacement(before, after, owner):
    require(before.keys() == after.keys() == HOSTS.keys() and owner in HOSTS, "Incomplete replacement check")
    for key, old in before.items():
        new = after[key]
        require((old["pod"] != new["pod"]) == (key == owner), f"Unexpected pod change for {key}")
        require({**old, "pod": new["pod"]} == new, f"Storage, bindings or database state changed for {key}")
