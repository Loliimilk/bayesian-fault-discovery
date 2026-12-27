"""Generate namespaced PostgreSQL resources from the store contract."""
import json
import re
import secrets

from bootstrap_kind import NAMESPACE, require
from local_env import REGISTRY, ROOT, database_hosts


def layout(registry):
    hosts = database_hosts(registry)
    require(registry["profile"] == "store-11-v1" and registry["interfaces"]["postgresql"]["port"] == 5432
            and [t["name"] for t in registry["targets"] if t["role"] == "http"] == ["gateway", *hosts]
            and len(registry["targets"]) == 11, "Unexpected store contract")
    return hosts


def postgres_image():
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    images = re.findall(r"^  image: (postgres:16-alpine@sha256:[0-9a-f]{64})$", compose, re.M)
    require(len(images) == 1, "Expected one pinned PostgreSQL image")
    return images[0]


HOSTS = layout(REGISTRY)
IMAGE = postgres_image()
INIT = "postgres-owner-v1"


def labels(uid, owner, component):
    return {"app.kubernetes.io/name": HOSTS[owner], "app.kubernetes.io/component": component,
            "app.kubernetes.io/part-of": NAMESPACE, "owner": owner, "lab-uid": uid}


def resource(kind, name, tags, **fields):
    api = {"StatefulSet": "apps/v1", "Job": "batch/v1"}.get(kind, "v1")
    key = "generateName" if kind == "Job" else "name"
    return {"apiVersion": api, "kind": kind, "metadata": {key: name, "namespace": NAMESPACE,
                                                         "labels": tags}, **fields}


def initializer(uid):
    return resource("ConfigMap", INIT, {"lab-uid": uid}, immutable=True,
                    data={"001-owner.sh": (ROOT / "infra/postgres/001-owner.sh").read_text(encoding="utf-8")})


def credentials(uid, owner):
    # Only the installer consumes these objects, via stdin. Never include them in a plan.
    for role in ("admin", "app"):
        yield resource("Secret", f"{owner}-db-{role}", labels(uid, owner, "credentials"),
                       immutable=True, type="Opaque", stringData={"password": secrets.token_urlsafe(32)})


def service(uid, owner):
    tags = labels(uid, owner, "database")
    return resource("Service", HOSTS[owner], tags, spec={
        "clusterIP": "None", "type": "ClusterIP", "selector": tags,
        "ports": [{"name": "postgres", "port": 5432, "targetPort": 5432, "protocol": "TCP"}]})


def statefulset(uid, owner):
    tags = labels(uid, owner, "database")
    host = HOSTS[owner]
    env = {"POSTGRES_USER": "postgres", "POSTGRES_DB": owner,
           "PGDATA": "/var/lib/postgresql/data/pgdata", "POSTGRES_PASSWORD_FILE": "/run/secrets/bootstrap",
           "POSTGRES_INITDB_ARGS": "--auth-local=peer --auth-host=scram-sha-256",
           "POSTGRES_HOST_AUTH_METHOD": "scram-sha-256"}
    ready = {"exec": {"command": ["pg_isready", "-h", "127.0.0.1", "-U", "postgres", "-d", owner]},
             "periodSeconds": 5, "timeoutSeconds": 3}
    container = {
        "name": "postgres", "image": IMAGE, "ports": [{"name": "postgres", "containerPort": 5432}],
        "env": [{"name": key, "value": value} for key, value in env.items()],
        "startupProbe": {**ready, "failureThreshold": 60}, "readinessProbe": ready,
        "livenessProbe": {"exec": {"command": ["sh", "-c", "kill -0 1"]}, "periodSeconds": 15},
        "resources": {"requests": {"cpu": "50m", "memory": "128Mi"}},
        "volumeMounts": [{"name": "data", "mountPath": "/var/lib/postgresql/data"},
                         {"name": "init", "mountPath": "/docker-entrypoint-initdb.d", "readOnly": True},
                         {"name": "credentials", "mountPath": "/run/secrets", "readOnly": True}]}
    sources = [{"secret": {"name": f"{host}-{role}", "items": [{"key": "password", "path": path}]}}
               for role, path in (("app", "application"), ("admin", "bootstrap"))]
    pod = {"automountServiceAccountToken": False, "containers": [container],
           "volumes": [{"name": "init", "configMap": {"name": INIT, "defaultMode": 0o444}},
                       {"name": "credentials", "projected": {"sources": sources, "defaultMode": 0o444}}]}
    claim = {"metadata": {"name": "data", "labels": tags},
             "spec": {"accessModes": ["ReadWriteOnce"], "storageClassName": "standard",
                      "resources": {"requests": {"storage": "1Gi"}}}}
    return resource("StatefulSet", host, tags, spec={
        "replicas": 1, "serviceName": host, "selector": {"matchLabels": tags},
        "template": {"metadata": {"labels": tags}, "spec": pod}, "volumeClaimTemplates": [claim],
        "persistentVolumeClaimRetentionPolicy": {"whenDeleted": "Retain", "whenScaled": "Retain"}})


def job(uid, owner, image, mode):
    require(mode in ("migrate", "check"), "Unknown database operation")
    tags = labels(uid, owner, mode)
    role = "admin" if mode == "migrate" else "app"
    host = HOSTS[owner]
    args = [f"migrate_{owner}.py"] if mode == "migrate" else ["kind_probe.py", json.dumps(HOSTS)]
    container = {
        "name": mode, "image": image, "imagePullPolicy": "Never", "command": ["python", "-B", *args],
        "env": [{"name": "PGDATABASE", "value": owner}, {"name": "PGHOST", "value": host}],
        "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                            "runAsNonRoot": True, "capabilities": {"drop": ["ALL"]}},
        "volumeMounts": [{"name": "login", "mountPath": f"/run/secrets/{owner}_{role}",
                          "subPath": "password", "readOnly": True}]}
    pod = {"restartPolicy": "Never", "automountServiceAccountToken": False, "containers": [container],
           "volumes": [{"name": "login", "secret": {"secretName": f"{host}-{role}"}}]}
    return resource("Job", f"{host}-{mode}-", tags, spec={
        "backoffLimit": 0, "activeDeadlineSeconds": 120, "ttlSecondsAfterFinished": 300,
        "template": {"metadata": {"labels": tags}, "spec": pod}})


def preview():
    uid = "preview"
    yield initializer(uid)
    for owner in HOSTS:
        yield service(uid, owner)
        yield statefulset(uid, owner)
        for mode in ("migrate", "check"):
            yield job(uid, owner, "bfd-db-tools:preview", mode)
