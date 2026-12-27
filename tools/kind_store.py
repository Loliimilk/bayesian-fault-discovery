"""Deploy or check the store on a verified Kind lab with five initialized databases."""
import argparse
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
import re
import secrets
import selectors
import subprocess
import time
from types import SimpleNamespace

from bootstrap_kind import CONTEXT, NAMESPACE, CheckError, locked_lab, require
from check_compose import Client, check_matrix, check_receipt, listing
from check_gateway import BROWSE, CHECKOUT
from check_stack import HASH_FILES, check_files
from kind_databases import Databases, clean_revision, load_image
from kind_db_checks import topology
from kind_postgres import HOSTS
from kind_services import ROLES, inventory, manifests
from local_env import ROOT
from reconcile_orders import reconcile
from trial_store import baseline, fixtures, save


@contextmanager
def forward(lab, namespace=NAMESPACE, resource="service/gateway", port=8080):
    args = [*lab.kubectl, "--context", CONTEXT, "--namespace", namespace, "port-forward",
            "--address", "127.0.0.1", resource, f":{port}"]
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                require(selector.select(timeout=20), f"{resource} forwarding timed out")
                line = proc.stdout.readline(256).decode().strip()
            match = re.fullmatch(rf"Forwarding from 127\.0\.0\.1:([0-9]+) -> {port}", line)
            require(match and proc.poll() is None, f"{resource} forwarding failed")
            yield "127.0.0.1:" + match[1]
            require(proc.poll() is None, f"{resource} forwarding stopped early")
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()


def check_routes(address):
    paths = ("/healthz", "/readyz", "/metrics", "/internal/prices", "/internal/authorizations")
    requests = [("GET", path) for path in paths] + [("POST", "/internal/authorizations")]
    for method, path in requests:
        conn = HTTPConnection(*address, timeout=5)
        try:
            conn.request(method, path, body=b"{}" if method == "POST" else None,
                         headers={"Content-Type": "application/json"})
            with conn.getresponse() as response:
                require(response.status == 404 and json.load(response)["error"]["code"] == "route_not_found",
                        f"Unexpected public route: {path}")
        finally:
            conn.close()


def reference(directory):
    """Read the healthy requests from a completed, single-use Compose run."""
    def read(name):
        return json.loads((directory / (name + ".json")).read_bytes())

    expected, manifest = baseline()
    initial, complete = read("initial"), read("complete")
    require(initial["project"] == complete["project"] and complete["requests"] == 16,
            "Incomplete Compose run")
    hashes = {key: value["sha256"] for key, value in manifest["owners"].items()}
    require(initial["hashes"] == hashes, "Different Compose seed data")
    browse = read("04-baseline")
    products = json.loads(browse["body"])
    require((browse["method"], browse["path"], browse["status"]) == ("GET", BROWSE, 200)
            and fixtures.encode(products) == fixtures.encode(listing(expected, "seattle")),
            "Different Compose listing")
    original, replay = read("01-original"), read("02-replay")
    receipt = json.loads(original["body"])
    check_receipt(receipt)
    for event in (original, replay):
        require((event["method"], event["path"], event["status"]) == ("POST", CHECKOUT, 201)
                and event["key"] and event["key"] == original["key"]
                and json.loads(event["request"]) == manifest["checkout"]
                and json.loads(event["body"]) == receipt, "Unexpected Compose checkout")
    return {"initial": hashes, "listing": fixtures.digest(products),
            "receipt": {k: v for k, v in receipt.items() if k != "order_id"}}


def exercise(binding, directory, comparison=None):
    expected, manifest = baseline()
    stack = SimpleNamespace(directory=directory, expected=expected, manifest=manifest)
    client = Client(stack, binding=binding)
    check_routes(client.address)
    products = client.request("browse", 200)
    if comparison:
        require(fixtures.digest(products) == comparison["listing"], "Listings differ across platforms")
    key = "kind-" + secrets.token_hex(16)
    save(directory / "checkout-intent.json", {"key": key, "body": client.body})
    receipt = client.request("checkout", 201, key)
    require(client.request("replay", 201, key) == receipt, "Replay returned a different receipt")
    if comparison:
        require({k: v for k, v in receipt.items() if k != "order_id"} == comparison["receipt"],
                "Receipts differ across platforms")
        save(directory / "compose-match.json", comparison)
    return receipt


class Store:
    def __init__(self, lab, uid, revision, directory):
        self.lab, self.uid, self.revision, self.directory = lab, uid, revision, directory
        self.db = Databases(lab, uid, "bfd-db-tools:" + revision)

    def objects(self):
        kinds = "deployments,rs,sts,svc,pods,pvc,endpointslices.discovery.k8s.io,ingresses"
        return json.loads(self.db.kubectl("get", kinds, "-o", "json"))["items"]

    def snapshot(self):
        return inventory(self.objects(), self.uid, self.revision)

    def wait_ready(self):
        deadline = time.monotonic() + 300
        while True:
            try:
                return self.snapshot()
            except (CheckError, KeyError) as error:
                if time.monotonic() >= deadline:
                    raise CheckError(f"Store readiness timed out. Last check: {error}") from None
                time.sleep(3)

    def guard(self):
        require(self.lab.run("status") == self.uid and clean_revision() == self.revision,
                "Lab or checkout changed")

    def fresh(self):
        objects = self.objects()
        require(not any(o["kind"] in {"Deployment", "ReplicaSet", "Ingress"} for o in objects)
                and {o["metadata"]["name"] for o in objects if o["kind"] == "Service"} == set(HOSTS.values()),
                "Expected only the five database services. Refusing to replace workloads.")
        require({o["metadata"]["name"] for o in objects if o["kind"] == "Pod"
                 and o["status"]["phase"] != "Succeeded"} == {host + "-0" for host in HOSTS.values()},
                "Unexpected active pod before installation")
        return topology(objects, self.uid)

    def install(self):
        initial = self.fresh()
        docs = manifests(self.uid, self.revision)
        load_image(self.lab, "kind-db", self.db.image)
        for doc in docs:
            if doc["kind"] == "Deployment":
                container = doc["spec"]["template"]["spec"]["containers"][0]
                load_image(self.lab, container["name"], container["image"])
        self.guard()
        save(self.directory / "databases.json", self.db.check())
        require(self.fresh() == initial, "Database bindings changed during build")
        for doc in docs:
            self.db.create(doc)
        return self.wait_ready()

    def run_in(self, targets, name, *args, stdin=None):
        pod = targets[name]["name"]
        flags = ["-i"] if stdin is not None else []
        cmd = [*self.lab.kubectl, "--context", CONTEXT, "--namespace", NAMESPACE,
               "exec", *flags, pod, "-c", name, "--", "python", "-B", *args]
        result = subprocess.run(cmd, input=stdin, capture_output=True, timeout=40)
        require(not result.returncode, f"Container check failed for {name}")
        return result.stdout

    def bindings(self, targets, databases):
        for name in ROLES:
            hashes = json.loads(self.run_in(targets, name, "-c", HASH_FILES))
            check_files(name, hashes)
        self.run_in(targets, "gateway", "-", stdin=(ROOT / "tests/gateway_probe.py").read_bytes())
        probe = (ROOT / "apps/store/db_probe.py").read_text(encoding="utf-8")
        reports = {owner: json.loads(self.run_in(targets, owner, "-c", probe, owner,
                                                stdin=json.dumps(HOSTS).encode())) for owner in HOSTS}
        save(self.directory / "roles.json", reports)
        check_matrix(reports, {k: v["database"]["versions"] for k, v in databases.items()})

    def journals(self, targets, phase, count):
        def read_only(action, flag, name, *args):
            require((action, flag, args) == ("exec", "-T", ("python", "-B", "journal_audit.py"))
                    and name in ("order", "payment"), "Only journal inspection is supported")
            return self.run_in(targets, name, "journal_audit.py")

        report = reconcile(read_only)
        save(self.directory / f"journals-{phase}.json", report)
        require(report["settled"] and report["order"]["counts"] == {
            "confirmed": count, "checking": 0, "pending": 0, "failed": 0}
            and report["payment"]["counts"] == {"authorized": count}, "Unexpected checkout journals")

    def accept(self, targets, comparison=None):
        databases = self.db.check()
        save(self.directory / "databases.json", databases)
        self.bindings(targets, databases)
        self.journals(targets, "before", 0)
        self.guard()
        require(self.snapshot() == targets, "Targets changed before checkout")
        with forward(self.lab) as binding:
            receipt = exercise(binding, self.directory, comparison)
        self.journals(targets, "after", 1)
        return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="action", required=True)
    modes.add_parser("plan")
    for action in ("install", "status", "accept"):
        mode = modes.add_parser(action)
        mode.add_argument("--context", required=True)
        if action == "accept":
            mode.add_argument("--confirm", choices=["create-test-order"], required=True)
            mode.add_argument("--compose-evidence", type=Path, help="Compare with a completed Compose run")
    args = parser.parse_args()
    if args.action == "plan":
        print(json.dumps(manifests("preview", "preview"), indent=2))
        return 0
    try:
        comparison = reference(args.compose_evidence) if getattr(args, "compose_evidence", None) else None
        with locked_lab(args.context, check_resources=args.action != "status") as lab:
            uid = lab.run("status")
            revision = clean_revision()
            directory = ROOT / "runs" / ("kind-store-" + secrets.token_hex(12))
            directory.mkdir(mode=0o700, parents=True, exist_ok=False)
            print("Local evidence:", directory, flush=True)
            save(directory / "run.json", {"revision": revision, "namespace_uid": uid, "action": args.action})
            store = Store(lab, uid, revision, directory)
            targets = store.install() if args.action == "install" else store.snapshot()
            save(directory / "targets.json", targets)
            receipt = store.accept(targets, comparison) if args.action == "accept" else None
            store.guard()
            final = store.snapshot()
            save(directory / "final-targets.json", final)
            require(final == targets, "Target identities or restart counts changed")
            save(directory / "success.json", {"targets": len(targets), "checkout": receipt})
            print("Verified 11 stable targets.", args.action, "passed")
        return 0
    except (RuntimeError, CheckError) as error:
        print("Stopped.", error)
    except (OSError, KeyError, TypeError, ValueError, HTTPException, subprocess.SubprocessError):
        print("Stopped. Build, client or platform check failed. Review any local evidence before retrying.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
