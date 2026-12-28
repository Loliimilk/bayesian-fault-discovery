"""Private Kind adapter for a coordinator holding the lab lock. No launch CLI."""
from contextlib import contextmanager
import json
import re
import subprocess

from bootstrap_kind import CONTEXT, NAMESPACE, NODE, locked_lab, require
from check_readiness import check_no_chaos
from delay_session import Clock, Session
import kind_chaos as chaos
from kind_store import Store
import plan_delay as pd
import record_run as rr


API = "/apis/chaos-mesh.org/v1alpha1"


class Journal:
    """A missing seal blocks the next attempt, including after process loss."""
    def __init__(self, root, run_id):
        require(re.fullmatch(rr.FIELDS["run_id"]["pattern"], run_id), "Invalid delay run ID")
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        for previous in root.iterdir():
            require(previous.is_dir() and not previous.is_symlink(), "Unexpected delay journal entry")
            seal = rr.safe_path(previous, "complete.json")
            require(seal.is_file() and json.loads(seal.read_bytes()) == {"run_id": previous.name, "removed": True},
                    "Unresolved delay run. Stop for operator review")
        self.directory = root / run_id
        self.directory.mkdir(mode=0o700, exist_ok=False)
        self.index = 0

    def write(self, entry):
        rr.publish(self.directory / f"{self.index:04d}.json", rr.encode(entry))
        self.index += 1

    def seal(self):
        rr.publish(self.directory / "complete.json", rr.encode({"run_id": self.directory.name, "removed": True}))


class KindNetwork:
    def __init__(self, store, controllers):
        self.store, self.lab, self.controllers = store, store.lab, controllers

    def guard(self):
        self.store.guard()
        pd.namespace_opt_in(self.lab, self.store.uid)
        require(chaos.pods(self.lab) == self.controllers, "Controller or daemon changed")

    def node_ms(self):
        return int(self.lab.docker("exec", NODE, "date", "+%s%3N"))

    def pods(self):
        return chaos.items(self.lab, "pods", "-n", NAMESPACE)

    def collection(self, kind):
        # One unpaginated Kubernetes LIST for every target of the same kind.
        data = json.loads(self.lab.kube("get", "--raw", f"{API}/{kind.lower()}"))
        meta = data["metadata"]
        require(data["kind"] == kind + "List" and meta["resourceVersion"] and not meta.get("continue")
                and isinstance(data["items"], list), "Incomplete network collection")
        return meta["resourceVersion"], data["items"]

    def networks(self):
        return self.collection("NetworkChaos")

    def states(self):
        return self.collection("PodNetworkChaos")

    def create(self, request):
        return json.loads(self.store.db.kubectl("create", "-f", "-", "-o", "json", body=request))

    def delete(self, row):
        # Never delete by name alone, including after an API timeout.
        meta = row["metadata"]
        require(meta["namespace"] == NAMESPACE and re.fullmatch("delay-[a-z0-9-]+", meta["name"])
                and meta["uid"] and meta["resourceVersion"], "Missing delete preconditions")
        require(self.lab.run("status") == self.store.uid, "Lab ownership changed during cleanup")
        path = f"{API}/namespaces/{NAMESPACE}/networkchaos/" + meta["name"]
        body = {"apiVersion": "v1", "kind": "DeleteOptions",
                "preconditions": {k: meta[k] for k in ("uid", "resourceVersion")}}
        result = subprocess.run([*self.lab.kubectl, "--context", CONTEXT, "--request-timeout=3s",
                                 "delete", "--raw", path, "-f", "-"], input=rr.encode(body),
                                capture_output=True, timeout=5)
        require(result.returncode == 0, "Conditional deletion failed")

    def verify_idle(self):
        require(self.lab.run("status") == self.store.uid, "Lab changed")
        check_no_chaos(self.lab)
        require(chaos.pods(self.lab) == self.controllers, "Recheck controller and daemon before continuing")


def prepare(lab, run_id, manifest, head, plan_sha256):
    """Build a single-use session inside the caller's existing lab lock."""
    command = pd.DelayCommand(pd.store_space(), tuple(manifest["delays_ms"]))
    require(command.active_count, "Use the control path for zero delay")
    release = chaos.verify_release(lab)
    uid = release["store_namespace_uid"]
    pd.namespace_opt_in(lab, uid)
    store = Store(lab, uid, manifest["source"]["commit"], None)
    api = KindNetwork(store, release["pods"])
    expected = store.snapshot()
    plan = pd.build_plan(run_id, command, uid, expected, api.pods())
    require(rr.digest(plan) == plan_sha256, "Review a fresh delay preview")
    journal = Journal(rr.safe_path(rr.ROOT, "runs/delays"), run_id)
    journal.write({"event": "admitted", "run_id": run_id, "namespace_uid": uid,
                   "plan_sha256": plan_sha256, "readiness_sha256": head, "controllers": release["pods"]})
    return store, Session(api, journal, plan, command, expected, Clock())


@contextmanager
def admitted(context, run_id, head, plan_sha256, *, opt_in):
    """Prepare before load. The caller must keep this scope open through cleanup."""
    require(opt_in == NAMESPACE, "Explicit store opt-in required")
    with locked_lab(context, check_resources=True, existing_only=True) as lab:
        manifest, receipt, _ = rr.verify(run_id, head)
        require(receipt and receipt["passed"] is True and head == receipt["stage_sha256"]
                and rr.source() == manifest["source"], "Invalid trial admission")
        _, session = prepare(lab, run_id, manifest, head, plan_sha256)
        available = True

        def execute():
            nonlocal available
            require(available, "Delay arm expired or consumed")
            available = False
            rr.verify(run_id, head)
            return session.run()

        try:
            yield execute
        finally:
            available = False
