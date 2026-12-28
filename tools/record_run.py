"""Freeze a trial plan and record its read-only admission result exactly once."""
import argparse
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import tempfile
from uuid import uuid4

from check_env import CheckError


ROOT = Path(__file__).resolve().parents[1]
SCHEMA = "contracts/run.schema.json"
FIELDS = json.loads((ROOT / SCHEMA).read_bytes())["properties"]
FIXED = {name: field["const"] for name, field in FIELDS.items() if "const" in field}
INPUTS = FIXED["inputs_sha256"]


def require(condition, message):
    if not condition:
        raise ValueError(message)


def encode(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def digest(value):
    return sha256(encode(value)).hexdigest()


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def timestamp(value):
    parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ")
    require(parsed.strftime("%Y-%m-%dT%H:%M:%S.%fZ") == value, "Invalid UTC timestamp")


def source():
    def git(*args):
        return subprocess.check_output(["git", "--no-optional-locks", *args], cwd=ROOT,
                                       stderr=subprocess.PIPE, timeout=20).decode().strip()

    require(not git("status", "--porcelain", "--untracked-files=all"), "A clean checkout is required")
    commit, tree = git("rev-parse", "HEAD", "HEAD^{tree}").splitlines()
    tracked = git("ls-tree", "-r", "--name-only", commit, "--", SCHEMA, *INPUTS).splitlines()
    require(set(tracked) == {SCHEMA, *INPUTS}, "Untracked or missing trial input")
    return {"commit": commit, "tree": tree, "dirty": False}


def plan(run_id, created, revision, python, seed, delays):
    require(re.fullmatch(FIELDS["run_id"]["pattern"], run_id), "Expected a lowercase UUIDv4")
    timestamp(created)
    require(re.fullmatch(FIELDS["python"]["pattern"], python), "Invalid Python version")
    require(set(revision) == {"commit", "tree", "dirty"} and revision["dirty"] is False,
            "Invalid source state")
    for field in ("commit", "tree"):
        require(re.fullmatch(FIELDS["source"]["properties"][field]["pattern"], revision[field]),
                "Invalid Git object ID")
    require(len(revision["tree"]) == len(revision["commit"]), "Mixed Git identifier lengths")
    require(type(seed) is int and 0 <= seed <= FIELDS["seed"]["maximum"], "Invalid seed")
    grid = FIELDS["delays_ms"]
    require(type(delays) is list and len(delays) == len(FIXED["target_order"]) == 11
            and all(type(d) is int and d in grid["items"]["enum"] for d in delays)
            and sum(d != 0 for d in delays) <= grid["maxContains"], "Invalid store-11-v1 delay vector")
    scenario = {k: FIXED[k] for k in ("profile", "target_order", "streams", "graph", "snapshot_sha256", "generator")}
    row = {**FIXED, "run_id": run_id, "created_utc": created, "source": revision,
           "python": python, "seed": seed, "delays_ms": delays,
           "scenario_sha256": digest({**scenario, "delays_ms": delays})}
    return {**deepcopy(row), "manifest_sha256": digest(row)}


def stage(manifest, started, finished, passed):
    timestamp(started)
    timestamp(finished)
    require(type(passed) is bool, "Invalid readiness result")
    require(not passed or manifest["created_utc"] <= started <= finished, "Clock reversal during admission")
    row = {"stage": "readiness", "run_id": manifest["run_id"], "manifest_sha256": manifest["manifest_sha256"],
           "started_utc": started, "finished_utc": finished, "passed": passed}
    return {**row, "stage_sha256": digest(row)}


def safe_path(root, relative):
    # Only use paths from the local contract, never from an imported run.
    require(not Path(relative).anchor and ".." not in Path(relative).parts, "Unsafe evidence path")
    path = root / relative
    require(not root.is_symlink() and path.resolve() == root.resolve() / relative,
            "Linked or unsafe evidence path")
    return path


def inputs(root):
    for name, expected in INPUTS.items():
        path = safe_path(root, name)
        require(path.is_file(), f"Missing input: {name}")
        raw = path.read_bytes()
        require(sha256(raw).hexdigest() == expected, f"Input checksum mismatch: {name}")
        yield name, raw


def publish(path, raw):
    """Expose complete bytes with a no-replace hard link on the same filesystem."""
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd, pending = tempfile.mkstemp(dir=path.parent, prefix=".pending-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(pending, path)
    finally:
        os.unlink(pending)


def directory(run_id):
    require(re.fullmatch(FIELDS["run_id"]["pattern"], run_id), "Expected a lowercase UUIDv4")
    return safe_path(ROOT, "runs/trials/" + run_id)


def initialize(seed, delays):
    revision = source()
    run_id = str(uuid4())
    manifest = plan(run_id, utc(), revision, platform.python_version(), seed, delays)
    data = dict(inputs(ROOT))
    path = directory(run_id)
    path.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name, raw in data.items():
        publish(safe_path(path, "inputs/" + name), raw)
    require(source() == revision, "Source changed while freezing inputs")
    # Publishing the manifest last is the commit point for this directory.
    publish(path / "run.json", encode(manifest))
    return run_id


def verify(run_id, expected=None):
    path = directory(run_id)
    raw = safe_path(path, "run.json").read_bytes()
    item = json.loads(raw)
    manifest = plan(run_id, item["created_utc"], item["source"], item["python"], item["seed"], item["delays_ms"])
    require(raw == encode(manifest), "Manifest differs from the frozen store-11-v1 contract or run ID")
    archive = safe_path(path, "inputs")
    # Verify each file against the trusted schema before accepting the set.
    verified = {name for name, _ in inputs(archive)}
    files = {f.relative_to(archive).as_posix() for f in archive.rglob("*") if not f.is_dir() or f.is_symlink()}
    require(files == verified, "Unexpected archived input")
    for entry in path.iterdir():
        require(entry.name in {"inputs", "run.json", "readiness.json"} or entry.name.startswith(".pending-"),
                "Unexpected file in trial directory")
    receipt = safe_path(path, "readiness.json")
    result = None
    head = manifest["manifest_sha256"]
    if receipt.exists():
        saved = receipt.read_bytes()
        event = json.loads(saved)
        result = stage(manifest, event["started_utc"], event["finished_utc"], event["passed"])
        require(saved == encode(result), "Invalid or foreign readiness record")
        head = result["stage_sha256"]
    require(expected is None or expected == head, "Evidence differs from the retained digest")
    return manifest, result, head


def readiness(run_id, context):
    from check_readiness import preflight

    record_readiness(run_id, lambda: preflight(context))


def record_readiness(run_id, check):
    """Record the same one-shot admission for standalone and already locked checks."""
    manifest, result, _ = verify(run_id)
    require(result is None, "Readiness already recorded. Use a new run.")
    require(source() == manifest["source"], "The checkout differs from the frozen revision")
    started = utc()
    passed = False
    try:
        check()
        require(source() == manifest["source"], "The checkout changed during admission")
        passed = True
    finally:
        record = stage(manifest, started, utc(), passed)
        publish(directory(run_id) / "readiness.json", encode(record))
    return record["stage_sha256"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="action", required=True)
    init = modes.add_parser("init")
    init.add_argument("--seed", required=True, type=int)
    init.add_argument("--delays-ms", nargs=11, type=int, default=[0] * 11, metavar="MS")
    check = modes.add_parser("verify")
    check.add_argument("run_id")
    check.add_argument("--expect", help="Previously retained digest of the latest record")
    ready = modes.add_parser("ready")
    ready.add_argument("run_id")
    ready.add_argument("--context", required=True)
    args = parser.parse_args()
    try:
        if args.action == "init":
            run_id = initialize(args.seed, args.delays_ms)
        else:
            run_id = args.run_id
        if args.action == "ready":
            readiness(run_id, args.context)
        manifest, result, head = verify(run_id, getattr(args, "expect", None))
        print(json.dumps({"run_id": run_id, "head_sha256": head, "scenario_sha256": manifest["scenario_sha256"],
                          "readiness_passed": None if result is None else result["passed"]}))
        return 0
    except (CheckError, ValueError, OSError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
        print("Stopped.", error if isinstance(error, (CheckError, ValueError)) else "Cannot confirm trial evidence")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
