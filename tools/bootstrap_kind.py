"""Manage only this checkout's single-node Kind lab on a local Docker engine."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess

from check_env import CheckError, read
from check_platform import CONTEXT, check_cluster, check_engine, check_host
from toolchain import BIN, ROOT, architecture, digest, pins, verify


NAME = "bfd-lab"
NODE = NAME + "-control-plane"
NAMESPACE = "bfd-store"
SPEC = ROOT / "infra/kind/cluster.yaml"
STATE = Path.home() / ".local/state/bayesian-fault-discovery" / NAME


def require(condition, reason):
    if not condition:
        raise CheckError(reason)


def command(args):
    # A failed create may have left resources behind. Never delete on error.
    try:
        subprocess.run(args, check=True, timeout=600)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise CheckError("Kind did not finish cleanly. Inspect the lab before retrying.") from exc


class Lab:
    def __init__(self, context, versions, state=STATE):
        self.context = context
        self.versions = versions
        self.config = state / "bfd-lab.kubeconfig"
        self.owner = state / "owner.json"
        self.image = versions["KIND_NODE_IMAGE"]
        self.kind = [str(BIN / "kind")]
        self.kubectl = [str(BIN / "kubectl"), "--kubeconfig", str(self.config)]

    def docker(self, *args):
        return read(["docker", "--context", self.context, *args], "Check the selected Docker engine")

    def kube(self, *args):
        return read([*self.kubectl, "--context", CONTEXT, "--request-timeout=10s", *args],
                    "Check the dedicated lab namespace")

    def nodes(self):
        # Empty output is valid here. A failed inventory must never look empty.
        result = subprocess.run(
            ["docker", "--context", self.context, "ps", "-a", "--no-trunc", "--format",
             '{{.ID}} {{.Names}} {{.Label "io.x-k8s.kind.cluster"}}'],
            capture_output=True, text=True, timeout=15, check=True)
        ids = []
        for line in result.stdout.splitlines():
            parts = line.split(maxsplit=2)
            require(len(parts) >= 2, "Incomplete Docker inventory")
            named = parts[1] == NODE
            labeled = parts[2:] == [NAME]
            require(named == labeled, "Unexpected container name or cluster label")
            if named:
                ids.append(parts[0])
        return ids

    def identity(self, engine, nodes):
        require(len(nodes) == 1, "Expected exactly one bfd-lab container")
        require(self.config.is_file() and not self.config.is_symlink(), "Missing private kubeconfig")
        expected = self.docker("image", "inspect", "--format", "{{.Id}}", self.image)
        actual = self.docker("container", "inspect", "--format", "{{.Image}}", nodes[0])
        require(actual == expected, "Node image differs from the pinned image")
        return {"checkout": str(ROOT), "context": self.context, "engine": engine,
                "container": nodes[0], "image": self.image, "spec": digest(SPEC),
                "kubeconfig": digest(self.config)}

    def ready(self):
        # An explicit --context can mask a changed current-context.
        active = read([*self.kubectl, "config", "current-context"], "Check the private kubeconfig")
        require(active == CONTEXT, "Unexpected current context in the private kubeconfig")
        check_cluster(self.versions, self.config)

    def namespace(self, action):
        obj = json.loads(self.kube(action, "namespace", NAMESPACE, "-o", "json"))
        meta = obj["metadata"]
        require(meta["name"] == NAMESPACE and meta["uid"] and not meta.get("deletionTimestamp")
                and obj["status"]["phase"] == "Active", "Expected an active lab namespace")
        return meta["uid"]

    def create(self, engine):
        command([*self.kind, "create", "cluster", "--name", NAME, "--config", str(SPEC),
                 "--image", self.image, "--kubeconfig", str(self.config), "--wait", "180s", "--retain"])
        identity = self.identity(engine, self.nodes())
        self.ready()
        identity["namespace_uid"] = self.namespace("create")
        with self.owner.open("x", encoding="utf-8") as file:
            json.dump(identity, file, sort_keys=True)
        print("Created bfd-lab and namespace", NAMESPACE)

    def run(self, action):
        engine = self.docker("info", "--format", "{{.ID}}")
        nodes = self.nodes()
        require(not self.owner.is_symlink() and not self.config.is_symlink(), "Linked lab state")
        if not self.owner.exists():
            require(not nodes and not self.config.exists(), "Unowned or incomplete lab. Refusing adoption.")
            require(action == "up", "No recorded lab for this checkout")
            self.create(engine)
            return

        require(self.owner.is_file(), "Invalid ownership record")
        recorded = json.loads(self.owner.read_text(encoding="utf-8"))
        namespace_uid = recorded.pop("namespace_uid")
        require(self.identity(engine, nodes) == recorded, "Lab ownership or configuration changed")
        self.ready()
        require(self.namespace("get") == namespace_uid, "Namespace was replaced")
        if action == "delete":
            require(self.nodes() == nodes, "Node changed before deletion")
            command([*self.kind, "delete", "cluster", "--name", NAME, "--kubeconfig", str(self.config)])
            require(not self.nodes(), "Node still present. Keeping ownership record.")
            self.config.unlink(missing_ok=True)
            self.owner.unlink()
            print("Deleted bfd-lab")
        else:
            print("Verified existing bfd-lab and namespace", NAMESPACE)
            return namespace_uid


@contextmanager
def locked_lab(context, *, check_resources, existing_only=False):
    architecture()
    import fcntl

    p = pins()
    verify(p)
    if check_resources:
        check_host()
    check_engine(p, context)
    require(not os.environ.get("KIND_EXPERIMENTAL_DOCKER_NETWORK"), "Unexpected Kind network override")
    os.umask(0o077)
    lock_path = STATE / "bootstrap.lock"
    if existing_only:
        require(STATE.is_dir() and lock_path.is_file() and not lock_path.is_symlink(),
                "Missing or linked lock for an existing lab")
    else:
        STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(STATE.resolve() == STATE and STATE.stat().st_uid == os.getuid()
            and not STATE.stat().st_mode & 0o077, "Expected a private Linux state directory")
    lab = Lab(context, p)
    os.environ.update(DOCKER_CONTEXT=context, KIND_EXPERIMENTAL_PROVIDER="docker",
                      KUBECONFIG=str(lab.config))
    with lock_path.open("r" if existing_only else "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CheckError("Another lab operation is active") from None
        yield lab


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["up", "status", "delete"])
    parser.add_argument("--context", required=True, help="Expected active local Docker context")
    parser.add_argument("--confirm", choices=[NAME], help="Required only for deletion")
    args = parser.parse_args()
    if (args.action == "delete") != bool(args.confirm):
        parser.error("Use --confirm bfd-lab only with delete")
    try:
        with locked_lab(args.context, check_resources=args.action == "up") as lab:
            lab.run(args.action)
    except CheckError as exc:
        print("Stopped.", exc)
        return 1
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        print("Stopped. Cannot verify local state or query the engine.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
