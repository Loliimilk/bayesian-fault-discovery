"""Configuration and minimal access for the single-node lab collector."""
import json

from bootstrap_kind import NAMESPACE, NODE
from kind_services import ROLES


MONITOR = "bfd-monitoring"
NAME = "bfd-prometheus"
IMAGE = "prom/prometheus:v3.13.7@sha256:51c6c8c4b7866c76507995b1a16559e32ea8e96a75f77aba60d681ff40a973b9"
INTERVAL = 5
POD_CPU = "pod_cpu_usage_seconds_total"
POD_MEMORY = "pod_memory_working_set_bytes"
CONFIG = "/etc/bfd"
RBAC = "rbac.authorization.k8s.io"


def configuration(uid, node_ip):
    meta = "__meta_kubernetes_pod_"
    role = meta + "label_app_kubernetes_io_name"
    # Keep scraping unready pods. Filtering on readiness would hide failed SQL checks.
    services = {
        "job_name": "store", "follow_redirects": False, "honor_timestamps": False,
        "kubernetes_sd_configs": [{"role": "pod", "namespaces": {"names": [NAMESPACE]},
                                   "selectors": [{"role": "pod", "label":
                                                  f"lab-uid={uid},app.kubernetes.io/component=http"}]}],
        "relabel_configs": [
            {"action": "keep", "source_labels": [meta + "phase", meta + "container_port_name",
                                                 meta + "container_port_number", role],
             "regex": "Running;management;9090;(" + "|".join(ROLES) + ")"},
            {"source_labels": [role], "target_label": "role"},
            {"source_labels": [meta + "name"], "target_label": "pod"},
            {"source_labels": [meta + "uid"], "target_label": "pod_uid"},
        ],
    }
    kubelet = {
        "job_name": "kubelet", "scheme": "https", "metrics_path": "/metrics/resource",
        "static_configs": [{"targets": [f"{node_ip}:10250"]}], "follow_redirects": False,
        "tls_config": {"ca_file": CONFIG + "/kubelet.crt", "server_name": NODE},
        "authorization": {"credentials_file": "/var/run/secrets/kubernetes.io/serviceaccount/token"},
        "honor_timestamps": True,
        "metric_relabel_configs": [{"action": "keep", "source_labels": ["namespace", "__name__"],
                                    "regex": f"{NAMESPACE};({POD_CPU}|{POD_MEMORY})"}],
    }
    return {"global": {"scrape_interval": f"{INTERVAL}s", "scrape_timeout": "4s"},
            "scrape_configs": [services, kubelet]}


def manifests(uid, node_ip, certificate):
    def obj(kind, namespace=MONITOR, **fields):
        metadata = {"name": NAME, "labels": {"lab-uid": uid}}
        if namespace:
            metadata["namespace"] = namespace
        version = RBAC + "/v1" if "Role" in kind else "v1"
        return {"apiVersion": version, "kind": kind, "metadata": metadata, **fields}

    namespace = {"apiVersion": "v1", "kind": "Namespace",
                 "metadata": {"name": MONITOR, "labels": {"lab-uid": uid}}}
    docs = [namespace, obj("ServiceAccount")]
    for space, rule in [
        (NAMESPACE, {"resources": ["pods"], "verbs": ["list", "watch"]}),
        (None, {"resources": ["nodes/metrics"], "resourceNames": [NODE], "verbs": ["get"]}),
    ]:
        kind = "Role" if space else "ClusterRole"
        docs.append(obj(kind, space, rules=[{"apiGroups": [""], **rule}]))
        docs.append(obj(kind + "Binding", space, roleRef={"apiGroup": RBAC, "kind": kind, "name": NAME},
                        subjects=[{"kind": "ServiceAccount", "namespace": MONITOR, "name": NAME}]))
    data = {"prometheus.yml": json.dumps(configuration(uid, node_ip), indent=2), "kubelet.crt": certificate}
    docs.append(obj("ConfigMap", immutable=True, data=data))
    container = {
        "name": NAME, "image": IMAGE, "imagePullPolicy": "IfNotPresent",
        "args": ["--config.file=" + CONFIG + "/prometheus.yml", "--storage.tsdb.path=/prometheus",
                 "--storage.tsdb.retention.time=6h", "--storage.tsdb.retention.size=512MB",
                 "--web.listen-address=127.0.0.1:9090"],
        "resources": {"requests": {"cpu": "100m", "memory": "128Mi"},
                      "limits": {"cpu": "500m", "memory": "512Mi"}},
        "securityContext": {"readOnlyRootFilesystem": True, "allowPrivilegeEscalation": False,
                            "capabilities": {"drop": ["ALL"]}},
        "volumeMounts": [{"name": "config", "mountPath": CONFIG, "readOnly": True},
                         {"name": "data", "mountPath": "/prometheus"}],
    }
    spec = {"serviceAccountName": NAME, "enableServiceLinks": False,
            "securityContext": {"runAsNonRoot": True, "runAsUser": 65534, "runAsGroup": 65534,
                                "fsGroup": 65534, "seccompProfile": {"type": "RuntimeDefault"}},
            "containers": [container], "volumes": [{"name": "config", "configMap": {"name": NAME}},
                                                   {"name": "data", "emptyDir": {"sizeLimit": "1Gi"}}]}
    docs.append(obj("Pod", spec=spec))
    return docs
