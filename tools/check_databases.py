"""Verify five PostgreSQL instances in a private, disposable Compose project."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import tempfile

from local_env import DATABASES, FILES, ROOT, provision


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def check_gateway(config, project, *, port=0):
    edge = config["networks"]["edge"]
    require(edge["name"] == project + "_edge" and not edge.get("external"), "Foreign edge network")
    for name, spec in config["services"].items():
        expected = {"edge"} if name == "gateway" else {"default"}
        if name in ("catalog", "order"):
            expected.add("edge")
        require(set(spec["networks"]) == expected, "Unexpected network membership")
    gateway = config["services"]["gateway"]
    require(gateway["environment"] == {"CATALOG_HOST": "catalog", "ORDER_HOST": "order"},
            "Unexpected Gateway environment")
    require(not any(gateway.get(k) for k in ("secrets", "volumes", "configs", "container_name",
                                            "network_mode", "image", "privileged")),
            "Unexpected Gateway binding")
    require(gateway["build"]["target"] == "gateway" and gateway["read_only"], "Unexpected Gateway build")
    ports = gateway.get("ports", [])
    require(len(ports) == 1 and ports[0].get("host_ip") == "127.0.0.1"
            and ports[0]["target"] == 8080 and ports[0].get("protocol") == "tcp"
            and str(ports[0].get("published", "0")) == str(port), "Unexpected Gateway port")


def check_config(config, project, folder, *, gateway=False):
    """Reject unexpected resources before allowing up or down --volumes."""
    require(re.fullmatch("bfdcheck[0-9a-f]{16}", project) and config["name"] == project,
            "Unexpected project name")
    check_database_layout(config, project, folder, gateway=gateway)


def check_database_layout(config, project, folder, *, gateway):
    require(set(config["services"]) == set(DATABASES.values()), "Unexpected services")
    require(set(config["volumes"]) == {f"{owner}-data" for owner in DATABASES}, "Unexpected volumes")
    expected_networks = {"default", "edge"} if gateway else {"default"}
    require(set(config["networks"]) == expected_networks, "Unexpected network")
    network = config["networks"]["default"]
    require(network["name"] == project + "_default" and not network.get("external"), "Foreign network")
    for owner, host in DATABASES.items():
        db = config["services"][host]
        volume = owner + "-data"
        spec = config["volumes"][volume]
        require(spec["name"] == project + "_" + volume and not spec.get("external")
                and not spec.get("driver_opts"), "External volume")
        require(not db.get("ports") and not db.get("container_name") and not db.get("network_mode"),
                "Unexpected host exposure")
        require(re.fullmatch(r"postgres:16-alpine@sha256:[0-9a-f]{64}", db["image"]),
                "Pin the PostgreSQL image by digest")
        require(db["environment"]["POSTGRES_DB"] == owner, "Database name mismatch")
        require("POSTGRES_PASSWORD" not in db["environment"] and
                db["environment"]["POSTGRES_PASSWORD_FILE"] == "/run/secrets/bootstrap",
                "Require a file-backed bootstrap secret")
        mount, = db["volumes"]
        require((mount["type"], mount["source"], mount["target"]) ==
                ("volume", volume, "/var/lib/postgresql/data"), "Unexpected data mount")
        require(len(db["secrets"]) == 2 and {s["target"]: s["source"] for s in db["secrets"]} ==
                {"application": owner + "_app", "bootstrap": owner + "_admin"}, "Wrong secret mapping")
    for name in FILES:
        expected = folder / "secrets" / name
        require(Path(config["secrets"][name]["file"]).resolve() == expected.resolve(), "Foreign secret file")


@contextmanager
def disposable_stack(folder, project, owners=(), *, gateway=False, retain_on_error=False):
    private = folder / "secrets"
    provision(private)
    values = {name: (private / name).read_bytes().strip() for name in FILES}
    require(set(owners) <= set(DATABASES), "Unsupported service")
    env = {k: v for k, v in os.environ.items() if not k.startswith("COMPOSE_")}
    compose = ["compose", "-p", project]
    if gateway:
        compose.extend(["-f", str(folder / "compose.stack.yaml")])
        env["BFD_GATEWAY_PORT"] = "0"
    else:
        compose.extend(["-f", str(folder / "compose.yaml")])
        for owner in owners:
            compose.extend(["-f", str(folder / f"compose.{owner}.yaml")])

    def docker(*args, stdin=None):
        run = subprocess.run(["docker", *args], cwd=folder, env=env, input=stdin, capture_output=True)
        for value in values.values():
            require(value not in run.stdout and value not in run.stderr, "Credential detected in Docker output")
        if run.returncode:
            raise RuntimeError(run.stderr.decode(errors="replace")[-900:] or "Docker command failed")
        return run.stdout

    config = json.loads(docker(*compose, "config", "--format", "json"))
    databases = {k: v for k, v in config["services"].items() if k in DATABASES.values()}
    check_config({**config, "services": databases}, project, folder, gateway=gateway)
    extra = set(config["services"]) - set(databases)
    expected = {name for owner in owners for name in (owner, owner + "-init")}
    if gateway:
        check_gateway(config, project)
        expected.add("gateway")
    require(extra == expected, "Unexpected services")
    for service in extra - {"gateway"}:
        owner = service.removesuffix("-init")
        spec = config["services"][service]
        if service in ("catalog", "order"):
            require(spec["environment"].get("INVENTORY_HOST") == "inventory" and
                    spec["environment"].get("PRICING_HOST") == "pricing", "Unexpected store dependency")
        if service == "order":
            require(spec["environment"].get("PAYMENT_HOST") == "payment", "Unexpected Payment host")
        credential = owner + ("_admin" if service.endswith("-init") else "_app")
        require(spec["environment"]["PGHOST"] == DATABASES[owner] and
                spec["environment"]["PGDATABASE"] == owner, "Wrong application database")
        require([s["source"] for s in spec["secrets"]] == [credential], "Unexpected application secret")
        require(not any(spec.get(k) for k in ("ports", "volumes", "container_name", "network_mode", "image")),
                "Unexpected application binding")
    resources = (("container", "-a"), ("volume",), ("network",))

    def check_absent():
        for kind, *flags in resources:
            matches = docker(kind, "ls", *flags, "-q", "--filter", "name=" + project)
            require(not matches.strip(), f"Unexpected {kind} for {project}")

    check_absent()
    tags = [f"{project}-{service}:latest" for service in extra]
    for tag in tags:
        require(not docker("image", "ls", "-q", tag).strip(), "Unexpected existing project image")

    def remove():
        docker(*compose, "down", "--volumes")
        for tag in tags:
            if docker("image", "ls", "-q", tag).strip():
                docker("image", "rm", tag)
        check_absent()
        print("Removed only the disposable containers, network and volumes.")

    try:
        yield docker, compose
    except BaseException:
        if retain_on_error:
            print("Inspection required. Keeping project", project, "and workspace", folder)
        else:
            remove()
        raise
    else:
        remove()


def exercise(folder, project, image):
    private = folder / "secrets"

    def run_pass(recreate):
        flags = ["--force-recreate"] if recreate else []
        docker(*compose, "up", "--wait", "--wait-timeout", "120", *flags)
        ids = docker(*compose, "ps", "-q").decode().split()
        require(len(ids) == 5, "Expected five running databases")
        containers = json.loads(docker("inspect", *ids))
        require(all(not c["HostConfig"]["PortBindings"] for c in containers), "Published port detected")
        mounts = []
        for owner in DATABASES:
            name = owner + "_app"
            mounts.extend(["--mount", f"type=bind,src={private / name},dst=/run/secrets/{name},readonly"])
        result = json.loads(docker(
            "run", "--rm", "-i", "--network", project + "_default", "--read-only",
            "--cap-drop=ALL", "--security-opt=no-new-privileges", *mounts, image,
            stdin=json.dumps(DATABASES).encode(),
        ))
        docker(*compose, "logs", "--no-color")
        require(set(result["instances"]) == set(DATABASES) and result["denied"] == 20,
                "Incomplete access matrix")
        require(len(set(result["instances"].values())) == 5, "Duplicate instance IDs")
        print("Recreated" if recreate else "Initial", "5 allowed, 20 rejected. Roles and migration verified.",
              flush=True)
        return set(ids), result["instances"]

    with disposable_stack(folder, project) as (docker, compose):
        values = {name: (private / name).read_bytes() for name in FILES}
        ids, before = run_pass(False)
        require(not provision(private), "Unexpected credential replacement")
        require(all((private / k).read_bytes() == v for k, v in values.items()), "Settings changed")
        replacements, after = run_pass(True)
        require(ids.isdisjoint(replacements) and before == after, "Persistence check failed")
        print("All five containers replaced. Database identities and settings preserved.")


def main():
    project = "bfdcheck" + secrets.token_hex(8)
    print("Disposable project", project, flush=True)
    image = subprocess.check_output([
        "docker", "build", "--quiet", "--platform", "linux/amd64",
        "-f", "apps/store/Dockerfile.db-check", "apps/store",
    ], cwd=ROOT, text=True).strip()
    with tempfile.TemporaryDirectory(prefix=project) as tmp:
        folder = Path(tmp)
        shutil.copyfile(ROOT / "compose.yaml", folder / "compose.yaml")
        shutil.copytree(ROOT / "infra/postgres", folder / "infra/postgres")
        exercise(folder, project, image)


if __name__ == "__main__":
    main()
