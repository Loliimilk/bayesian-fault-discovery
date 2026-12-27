"""Install or check the five PostgreSQL instances in an owned, idle Kind lab."""
import argparse
import json
import re
import subprocess
import time

from bootstrap_kind import CONTEXT, NAME, NAMESPACE, CheckError, locked_lab, require
from kind_db_checks import matrix, replacement, topology
from kind_postgres import HOSTS, credentials, initializer, job, preview, service, statefulset
from local_env import ROOT


def clean_revision():
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()

    revision = git("rev-parse", "HEAD")
    require(re.fullmatch("[0-9a-f]{40}", revision) and not git("status", "--porcelain", "--untracked-files=all"),
            "Build from a clean Git checkout")
    return revision


def load_image(lab, target, image):
    subprocess.run(["docker", "--context", lab.context, "build", "--platform", "linux/amd64",
                    "--target", target, "-f", "Dockerfile.service", "-t", image, "."],
                   cwd=ROOT / "apps/store", timeout=600, check=True)
    lab.run("status")
    subprocess.run([*lab.kind, "load", "docker-image", image, "--name", NAME], timeout=300, check=True)


def build(lab):
    image = "bfd-db-tools:" + clean_revision()
    load_image(lab, "kind-db", image)
    return image


def eviction(owner, pod_uid):
    require(owner in HOSTS and pod_uid, "Expected a specific database pod")
    return {"apiVersion": "policy/v1", "kind": "Eviction",
            "metadata": {"name": HOSTS[owner] + "-0", "namespace": NAMESPACE},
            "deleteOptions": {"preconditions": {"uid": pod_uid}}}


class Databases:
    def __init__(self, lab, uid, image):
        self.lab, self.uid, self.image = lab, uid, image

    def kubectl(self, *args, body=None):
        # Capture both streams. API diagnostics on a failed Secret create can echo the request.
        cmd = [*self.lab.kubectl, "--context", CONTEXT, "--namespace", NAMESPACE,
               "--request-timeout=20s", *args]
        result = subprocess.run(cmd, input=json.dumps(body).encode() if body is not None else None,
                                capture_output=True, timeout=30)
        require(not result.returncode, f"kubectl {args[0]} failed in {NAMESPACE}. Inspect resource status.")
        return result.stdout.decode().strip()

    def create(self, obj):
        require(obj["metadata"]["namespace"] == NAMESPACE, "Wrong namespace")
        return self.kubectl("create", "-f", "-", "-o", "name", body=obj)

    def fresh(self):
        names = self.kubectl("get", "pods,sts,svc,pvc,secrets,jobs,deployments,configmaps", "-o", "name")
        require(set(names.splitlines()) <= {"configmap/kube-root-ca.crt"},
                "Installation requires a fresh namespace. Never replace existing credentials or claims.")
        require(self.kubectl("get", "storageclass", "standard", "-o", "name"), "Missing standard storage")

    def snapshot(self):
        data = self.kubectl("get", "sts,svc,pods,pvc,endpointslices.discovery.k8s.io", "-o", "json")
        return topology(json.loads(data)["items"], self.uid)

    def wait_ready(self, changed=None):
        deadline = time.monotonic() + 360
        while True:
            try:
                current = self.snapshot()
                if changed:
                    owner, old = changed
                    require(current[owner]["pod"] != old, "Still waiting for the replacement pod")
                return current
            except (CheckError, KeyError) as error:
                if time.monotonic() >= deadline:
                    raise CheckError(f"Database readiness timed out. Last check: {error}") from None
                time.sleep(3)

    def run_job(self, owner, mode):
        name = self.create(job(self.uid, owner, self.image, mode))
        require(name.startswith(f"job.batch/{HOSTS[owner]}-{mode}-"), "Unexpected Job identity")
        deadline = time.monotonic() + 150
        while time.monotonic() < deadline:
            status = json.loads(self.kubectl("get", name, "-o", "json")).get("status", {})
            conditions = {c["type"] for c in status.get("conditions", []) if c["status"] == "True"}
            require("Failed" not in conditions, f"{owner} {mode} failed. Inspect {name} before expiry.")
            if "Complete" in conditions:
                if mode == "check":
                    return json.loads(self.kubectl("logs", name))
                return
            time.sleep(2)
        raise CheckError(f"Timed out waiting for {name}")

    def install(self):
        self.fresh()
        self.create(initializer(self.uid))
        for owner in HOSTS:
            for obj in credentials(self.uid, owner):
                self.create(obj)
            self.create(service(self.uid, owner))
            self.create(statefulset(self.uid, owner))
        self.wait_ready()
        for owner in HOSTS:
            self.run_job(owner, "migrate")

    def check(self):
        before = self.snapshot()
        reports = {owner: self.run_job(owner, "check") for owner in HOSTS}
        matrix(reports)
        require(before == self.snapshot(), "Database binding changed during verification")
        return {key: {**before[key], "database": reports[key]} for key in HOSTS}

    def replace(self, owner, before):
        require(self.lab.run("status") == self.uid, "Namespace changed")
        current = self.snapshot()
        require(all({**current[k], "database": before[k]["database"]} == before[k] for k in HOSTS),
                "Database binding changed before eviction")
        old = before[owner]["pod"]
        path = f"/api/v1/namespaces/{NAMESPACE}/pods/{HOSTS[owner]}-0/eviction"
        self.kubectl("create", "--raw", path, "-f", "-", body=eviction(owner, old))
        self.wait_ready((owner, old))
        after = self.check()
        replacement(before, after, owner)
        return after


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="action", required=True)
    modes.add_parser("plan")
    for action in ("install", "verify", "replace"):
        mode = modes.add_parser(action)
        mode.add_argument("--context", required=True)
        if action == "replace":
            mode.add_argument("--owner", choices=list(HOSTS), required=True)
            mode.add_argument("--confirm", choices=["evict-one-pod"], required=True)
    args = parser.parse_args()
    if args.action == "plan":
        print(json.dumps(list(preview()), indent=2))
        return 0
    try:
        with locked_lab(args.context, check_resources=True) as lab:
            uid = lab.run("status")
            image = build(lab)
            require(lab.run("status") == uid, "Lab changed during image load")
            db = Databases(lab, uid, image)
            if args.action == "install":
                db.install()
            before = db.check()
            print(json.dumps({"image": image, "initial": before}, sort_keys=True), flush=True)
            if args.action == "replace":
                after = db.replace(args.owner, before)
                print(json.dumps({"replaced": args.owner, "final": after}, sort_keys=True))
    except CheckError as error:
        print("Stopped.", error)
        return 1
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
        print("Stopped. Build failed or database check returned incomplete data.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
