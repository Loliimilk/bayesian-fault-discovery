"""Install or verify Prometheus for a stable, idle store in the owned Kind lab."""
import argparse
from http.client import HTTPException
from ipaddress import IPv4Address
import json
import re
import secrets
import ssl
import subprocess
import time

from bootstrap_kind import CONTEXT, NODE, CheckError, locked_lab, require
from kind_databases import clean_revision
from kind_db_checks import single
from kind_store import Store, forward
from local_env import ROOT
from prometheus_config import IMAGE, INTERVAL, MONITOR, NAME, manifests
from telemetry import RAW, TRAFFIC, WINDOW, audit, query
from trial_store import save


def node_inputs(lab):
    node = json.loads(lab.kube("get", "node", NODE, "-o", "json"))
    address = single([a["address"] for a in node["status"]["addresses"] if a["type"] == "InternalIP"],
                     "Expected one internal node address")
    ip = IPv4Address(address)
    require(ip.is_private and not ip.is_loopback and not ip.is_unspecified and not ip.is_link_local,
            "Expected a private IPv4 Kind address")
    # Read only the public serving certificate from the already verified Kind container.
    cert = lab.docker("exec", NODE, "cat", "/var/lib/kubelet/pki/kubelet.crt")
    require(re.fullmatch(r"-----BEGIN CERTIFICATE-----\n[A-Za-z0-9+/=\n]+-----END CERTIFICATE-----", cert),
            "Expected one public kubelet certificate")
    ssl.PEM_cert_to_DER_cert(cert)
    return str(ip), cert + "\n"


def install(lab, docs):
    # Create the namespace first. Never adopt or patch an existing installation.
    for obj in docs:
        proc = subprocess.run([*lab.kubectl, "--context", CONTEXT, "--request-timeout=30s",
                               "create", "-f", "-", "-o", "name"],
                              input=json.dumps(obj).encode(), timeout=40, capture_output=True)
        require(proc.returncode == 0, f"Could not create {obj['kind']}. Inspect the lab before retrying.")
    subprocess.run([*lab.kubectl, "--context", CONTEXT, "-n", MONITOR, "wait", "pod/" + NAME,
                    "--for=condition=Ready", "--timeout=180s"], check=True, timeout=190)


def identity(lab, docs):
    identities = {}
    for expected in docs:
        kind, meta = expected["kind"], expected["metadata"]
        args = ["-n", meta["namespace"]] if "namespace" in meta else []
        obj = json.loads(lab.kube("get", kind, meta["name"], *args, "-o", "json"))
        actual = obj["metadata"]
        require(meta["labels"].items() <= actual["labels"].items() and not actual.get("deletionTimestamp"),
                f"Unexpected monitoring resource: {kind}")
        identities[kind] = actual["uid"]
        for key in ("rules", "subjects", "roleRef", "data", "immutable"):
            if key in expected:
                require(obj[key] == expected[key], f"Unexpected {key} for {kind}")
        if kind == "Pod":
            spec = obj["spec"]
            container = single(spec["containers"], "Expected one Prometheus container")
            status = single(obj["status"]["containerStatuses"], "Expected one Prometheus status")
            config = single([v for v in spec["volumes"] if v["name"] == "config"], "Missing config")
            require(spec["serviceAccountName"] == NAME and not spec.get("hostNetwork")
                    and config["configMap"]["name"] == NAME and not config["configMap"].get("items")
                    and container["image"] == IMAGE and not container.get("command")
                    and container["args"] == expected["spec"]["containers"][0]["args"]
                    and status["ready"] and status["containerID"] and status["imageID"],
                    "Prometheus pod changed or is not ready")
            identities.update(container=status["containerID"], image=status["imageID"],
                              restarts=status["restartCount"])
    return identities


def collect(binding, directory, targets):
    # Allow discovery and a full scrape timeout before selecting a closed historical window.
    time.sleep(20 + WINDOW + INTERVAL)
    end = int(float(query(binding, "time()", None, "scalar")[1])) - INTERVAL
    rows = query(binding, RAW, end, "matrix")
    save(directory / "samples.json", {"query": RAW, "end": end, "result": rows})
    report = audit(targets, rows, end)
    save(directory / "coverage.json", report)
    require(not report["problems"], "Incomplete telemetry. See coverage.json.")
    for name, expr in TRAFFIC.items():
        result = query(binding, expr, end, "vector")
        save(directory / (name + ".json"), {"query": expr, "end": end, "result": result})


def run(lab, action):
    uid, revision = lab.run("status"), clean_revision()
    directory = ROOT / "runs" / ("telemetry-" + secrets.token_hex(12))
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    print("Local evidence:", directory, flush=True)
    save(directory / "run.json", {"action": action, "revision": revision, "namespace_uid": uid, "image": IMAGE})
    store = Store(lab, uid, revision, directory)
    targets = store.snapshot()
    save(directory / "targets.json", targets)
    docs = manifests(uid, *node_inputs(lab))
    save(directory / "config.json", json.loads(docs[-2]["data"]["prometheus.yml"]))
    if action == "install":
        store.guard()
        install(lab, docs)
    before = identity(lab, docs)
    save(directory / "monitor.json", before)
    require(store.snapshot() == targets, "Targets changed before collection")
    with forward(lab, MONITOR, "pod/" + NAME, 9090) as binding:
        collect(binding, directory, targets)
    store.guard()
    final, after = store.snapshot(), identity(lab, docs)
    save(directory / "final-targets.json", final)
    save(directory / "final-monitor.json", after)
    require(final == targets and after == before, "Target or collector identity changed")
    save(directory / "success.json", {"services": 6, "databases": 5, "pods": 11, "seconds": WINDOW})
    print("Verified service, SQL and pod coverage over one minute.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="action", required=True)
    modes.add_parser("plan")
    for action in ("install", "verify"):
        modes.add_parser(action).add_argument("--context", required=True)
    args = parser.parse_args()
    if args.action == "plan":
        print(json.dumps(manifests("preview", "192.0.2.1", "preview"), indent=2))
        return 0
    try:
        with locked_lab(args.context, check_resources=True) as lab:
            run(lab, args.action)
        return 0
    except (RuntimeError, CheckError) as error:
        print("Stopped.", error)
    except (OSError, KeyError, TypeError, ValueError, HTTPException, subprocess.SubprocessError):
        print("Stopped. Inspect lab readiness and local evidence before retrying.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
