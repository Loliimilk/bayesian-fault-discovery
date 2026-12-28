"""Copy a finished k6 capture from its retained claim without deleting resources."""
from hashlib import sha256
import json
import subprocess
import time
from uuid import UUID

from bootstrap_kind import CONTEXT, NODE, require
import record_run as rr


SUFFIXES = ("events.jsonl", "metrics.jsonl", "summary.json")
# The reader opens exactly one regular file on the read-only mount. Compute
# its hash on the node before emitting the bytes over a non-TTY exec stream.
READ_FILE = """import hashlib, os, stat, sys
fd = os.open('/capture/' + sys.argv[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
with os.fdopen(fd, 'rb') as f:
    info = os.fstat(f.fileno())
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 64 * 1024**2:
        raise ValueError('invalid capture file')
    data = f.read(info.st_size + 1)
    if len(data) != info.st_size:
        raise ValueError('capture changed')
    sys.stdout.buffer.write(hashlib.sha256(data).hexdigest().encode() + b'\\n' + data)
"""


def reader(plan):
    return {
        "apiVersion": "v1", "kind": "Pod",
        "metadata": {"name": "capture-reader", "namespace": "bfd-load-" + plan["run_id"]},
        "spec": {
            "automountServiceAccountToken": False, "enableServiceLinks": False,
            "restartPolicy": "Never", "activeDeadlineSeconds": 300,
            "securityContext": {"runAsNonRoot": True, "runAsUser": 12345, "runAsGroup": 12345,
                                "seccompProfile": {"type": "RuntimeDefault"}},
            "containers": [{
                "name": "reader", "image": plan["configured"]["base_image"],
                "command": ["python", "-I", "-B", "-c", "import time; time.sleep(240)"],
                "resources": {"limits": {"cpu": "500m", "memory": "256Mi"}},
                "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                    "capabilities": {"drop": ["ALL"]}},
                "volumeMounts": [{"name": "data", "mountPath": "/capture", "readOnly": True}],
            }],
            "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": "capture", "readOnly": True}}],
        },
    }


def _kubectl(lab, args, data=None):
    proc = subprocess.run([*lab.kubectl, "--context", CONTEXT, *args], input=data, capture_output=True, timeout=60)
    require(proc.returncode == 0, "Capture export failed. Preserve the Job and claim.")
    return proc.stdout


def _check_claim(lab, namespace, uids, *, bound=True):
    for kind, name in (("Namespace", namespace), ("PersistentVolumeClaim", "capture")):
        flags = [] if kind == "Namespace" else ["-n", namespace]
        obj = json.loads(lab.kube("get", kind, name, *flags, "-o", "json"))
        require(obj["metadata"]["uid"] == uids[kind] and not obj["metadata"].get("deletionTimestamp"),
                "Load namespace or claim changed")
        if flags and bound:
            require(obj["status"]["phase"] == "Bound", "Capture volume is not bound")


def start_reader(lab, plan, uids, directory):
    doc = reader(plan)
    ns = doc["metadata"]["namespace"]
    _check_claim(lab, ns, uids, bound=False)
    created = json.loads(_kubectl(lab, ["create", "-f", "-", "-o", "json"], rr.encode(doc)))
    reader_uid = created["metadata"]["uid"]
    rr.publish(directory / "reader.json", rr.encode({"uid": reader_uid, "namespace": ns}))
    check_reader(lab, plan, reader_uid)
    _check_claim(lab, ns, uids)
    return reader_uid


def check_reader(lab, plan, reader_uid):
    doc = reader(plan)
    ns = doc["metadata"]["namespace"]
    deadline = time.monotonic() + 120
    while True:
        pod = json.loads(lab.kube("get", "pod", "capture-reader", "-n", ns, "-o", "json"))
        require(pod["metadata"]["uid"] == reader_uid and not pod["metadata"].get("deletionTimestamp"),
                "Reader pod changed")
        if pod["status"]["phase"] == "Running":
            break
        require(pod["status"]["phase"] == "Pending" and time.monotonic() < deadline, "Reader unavailable")
        time.sleep(1)
    spec = pod["spec"]
    require(spec["nodeName"] == NODE and spec["volumes"] == doc["spec"]["volumes"]
            and len(spec["containers"]) == 1 and not spec.get("initContainers")
            and spec["automountServiceAccountToken"] is False
            and all(spec["containers"][0][k] == doc["spec"]["containers"][0][k]
                    for k in ("name", "image", "command", "volumeMounts")), "Unexpected reader configuration")


def copy_capture(lab, plan, uids, capture_id, directory):
    require(str(UUID(capture_id)) == capture_id and UUID(capture_id).version == 4, "Invalid capture UID")
    ns = reader(plan)["metadata"]["namespace"]
    path = rr.safe_path(directory, "reader.json")
    if path.exists():
        receipt = json.loads(path.read_bytes())
        require(receipt["namespace"] == ns, "Reader belongs to another namespace")
        check_reader(lab, plan, receipt["uid"])
        _check_claim(lab, ns, uids)
    else:
        start_reader(lab, plan, uids, directory)
    hashes = {}
    for suffix in SUFFIXES:
        filename = capture_id + "." + suffix
        raw = _kubectl(lab, ["exec", "-n", ns, "capture-reader", "-c", "reader", "--",
                             "python", "-I", "-B", "-c", READ_FILE, filename])
        digest, _, data = raw.partition(b"\n")
        require(data and sha256(data).hexdigest().encode() == digest, "Capture transfer checksum mismatch")
        path = rr.safe_path(directory, filename)
        rr.publish(path, data)
        require(sha256(path.read_bytes()).hexdigest().encode() == digest, "Capture readback mismatch")
        hashes[filename] = digest.decode()
    _check_claim(lab, ns, uids)
    return hashes
