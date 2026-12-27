"""Check the local Compose model and running store without changing its data."""
import hashlib
import json
import os
from pathlib import Path
import subprocess

from check_databases import check_database_layout, check_gateway, require
from local_env import DATABASES, REGISTRY, ROOT


STORE = ROOT / "apps/store"
TARGETS = {item["name"] for item in REGISTRY["targets"]}
JOBS = {name + "-init" for name in DATABASES}
UPSTREAM = {
    "gateway": ("catalog", "order"),
    "catalog": ("inventory", "pricing"),
    "order": ("inventory", "pricing", "payment"),
}
COMMON = ("requirements.lock", "database.py", "service_db.py", "http_service.py", "store_metrics.py")
FILES = {
    "gateway": ("gateway.py", "downstream.py", "http_service.py", "store_metrics.py",
                "storefront/index.html",
                "storefront/app.js", "storefront/styles.css", "storefront/checkout.mjs"),
    "inventory": (*COMMON, "inventory.py"),
    "pricing": (*COMMON, "pricing.py", "cart.py"),
    "payment": (*COMMON, "payment.py", "journal_audit.py"),
    "catalog": (*COMMON, "catalog.py", "downstream.py"),
    "order": (*COMMON, "order.py", "cart.py", "downstream.py", "journal_audit.py", "recovery.py"),
}
HASH_FILES = """
import hashlib, json
from pathlib import Path
print(json.dumps({str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in Path('.').rglob('*') if p.is_file()}))
"""


def check_role(name, spec):
    require(spec["platform"] == "linux/amd64", f"{name}: wrong platform")
    if name not in JOBS:
        health = spec.get("healthcheck", {})
        probe = "pg_isready" if name in DATABASES.values() else "http://127.0.0.1:9090/readyz"
        require(not health.get("disable") and probe in " ".join(health.get("test", [])),
                f"{name}: missing readiness probe")
    if name in DATABASES.values():
        return
    build = spec["build"]
    require(Path(build["context"]).resolve() == STORE and build["dockerfile"] == "Dockerfile.service"
            and build["target"] == name, f"{name}: unexpected build")
    require(spec["read_only"] and not spec.get("volumes") and not spec.get("privileged")
            and not spec.get("network_mode") and not spec.get("image"), f"{name}: unexpected binding")
    require(name == "gateway" or not spec.get("ports"), f"{name}: unexpected host port")
    env = {peer.upper() + "_HOST": peer for peer in UPSTREAM.get(name, ())}
    deps = dict.fromkeys(UPSTREAM.get(name, ()), "service_healthy")
    if name != "gateway":
        owner = name.removesuffix("-init")
        env.update(PGHOST=DATABASES[owner], PGDATABASE=owner)
        deps[DATABASES[owner]] = "service_healthy"
        if name not in JOBS:
            deps[name + "-init"] = "service_completed_successfully"
        credential = owner + ("_admin" if name in JOBS else "_app")
        require([item["source"] for item in spec["secrets"]] == [credential], f"{name}: wrong secret")
    require(spec["environment"] == env, f"{name}: wrong connections")
    actual = spec.get("depends_on", {})
    require(set(actual) == set(deps) and all(actual[k]["condition"] == condition
            and actual[k].get("required", True) for k, condition in deps.items()), f"{name}: startup order")


def check_model(config, port):
    require(1 <= port <= 65535, "Select a fixed Gateway port")
    services = config["services"]
    require(set(services) == TARGETS | JOBS, "Unexpected Compose services")
    databases = {name: services[name] for name in DATABASES.values()}
    check_database_layout({**config, "services": databases}, config["name"], ROOT, gateway=True)
    check_gateway(config, config["name"], port=port)
    for name, spec in services.items():
        check_role(name, spec)


def check_live(rows, port):
    require(len(rows) == len(TARGETS | JOBS) and {r[0] for r in rows} == TARGETS | JOBS,
            "Expected one container per target and initialization job")
    for name, status, code, health, ports in rows:
        if name in JOBS:
            require(status == "exited" and code == 0, f"{name}: initialization incomplete")
        else:
            require(status == "running" and health == "healthy", f"{name}: unhealthy")
        published = {key: value for key, value in (ports or {}).items() if value}
        expected = {"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(port)}]}
        require(published == (expected if name == "gateway" else {}), f"{name}: unexpected live ports")


def check_files(name, hashes):
    expected = {p: hashlib.sha256((STORE / p).read_bytes()).hexdigest() for p in FILES[name]}
    require(hashes == expected, f"{name}: packaged files differ from checkout. Rebuild the stack.")


def main():
    def docker(*args):
        return subprocess.check_output(["docker", *args], cwd=ROOT, timeout=60)

    port = int(os.getenv("BFD_GATEWAY_PORT") or 8787)
    compose = ("compose", "-f", "compose.stack.yaml")
    config = json.loads(docker(*compose, "config", "--format", "json"))
    check_model(config, port)
    ids = docker("ps", "-aq", "--no-trunc", "--filter",
                 "label=com.docker.compose.project=" + config["name"]).decode().split()
    require(ids, "Start the stack first")
    template = ('[{{json (index .Config.Labels "com.docker.compose.service")}},'
                '{{json .State.Status}},{{.State.ExitCode}},'
                '{{if .State.Health}}{{json .State.Health.Status}}{{else}}null{{end}},'
                '{{json .NetworkSettings.Ports}}]')
    rows = [json.loads(line) for line in docker("inspect", "--format", template, *ids).splitlines()]
    check_live(rows, port)
    for container, (name, *_) in zip(ids, rows):
        if name in FILES:
            check_files(name, json.loads(docker("exec", "-w", "/srv/store", container,
                                                "python", "-B", "-c", HASH_FILES)))
    print("11 healthy targets, 5 completed jobs. All six application file sets match.")
    print(f"Only published port: http://127.0.0.1:{port}")


if __name__ == "__main__":
    main()
