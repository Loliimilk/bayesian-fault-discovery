"""Measure a disposable store on the local engine without stopping other projects."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import secrets
import subprocess
import time

from check_compose import Client
from check_databases import require
from check_service import service_stack
from check_stack import TARGETS
from footprint import ENGINE_SCRIPT, GIB, MIB, TARGET_SCRIPT, reader, sample, summarize
from local_env import DATABASES, ROOT
from trial_state import Trial
from trial_store import save


INTERVALS = 8


class Pressure(RuntimeError):
    """Stop the functional check when the local machine is short of resources."""


def guard(frame, before=False):
    host, engine = frame["host"], frame["engine"]
    if host["available"] < (1024 if before else 256) * MIB:
        raise Pressure("Low host memory")
    if engine["available"] < (1536 if before else 512) * MIB:
        raise Pressure("Low engine memory")
    if min(host["system_free"], host["work_free"], engine["disk_free"]) < 2 * GIB:
        raise Pressure("Low disk space")


def docker(*args):
    return subprocess.check_output(["docker", *args], cwd=ROOT, timeout=60).decode().strip()


def metadata():
    template = "{{.ServerVersion}} {{.OSType}} {{.Architecture}} {{.CgroupVersion}} {{.NCPU}} {{.MemTotal}}"
    version, system, arch, cgroups, cpus, ram = docker("info", "--format", template).split()
    require(system == "linux" and arch in ("amd64", "x86_64") and cgroups == "2",
            "Use the local Linux amd64 engine with cgroup v2")
    config = json.loads(docker("compose", "-f", "compose.stack.yaml", "config", "--format", "json"))
    image = config["services"]["catalog-db"]["image"]
    require("@sha256:" in image, "Use a pinned observer image")
    return {"utc": datetime.now(timezone.utc).isoformat(), "host": platform.system(),
            "host_release": platform.release(), "host_cpus": os.cpu_count(),
            "python": platform.python_version(), "docker": version, "compose": docker("compose", "version", "--short"),
            "engine_cpus": int(cpus), "engine_ram": int(ram), "arch": arch,
            "other_containers": len(docker("ps", "-q").splitlines()), "observer_image": image}


def restarts(stack):
    ids = {stack.ids[name]: name for name in TARGETS}
    template = "{{.Id}} {{.RestartCount}} {{.State.OOMKilled}} {{.State.StartedAt}}"
    output = docker("inspect", "--format", template, *ids)
    result = {}
    for line in output.splitlines():
        ident, count, killed, started = line.split()
        require(killed == "false" and int(count) >= 0, "Unexpected container state")
        result[ids[ident]] = {"count": int(count), "started": started}
    require(set(result) == TARGETS, "Incomplete restart data")
    return result


def phase(directory, name, engine, targets, stack=None, client=None):
    frames = []
    previous = restarts(stack) if stack else {}
    for tick in range(INTERVALS + 1):
        if frames:
            time.sleep(max(0, frames[-1]["time"] + 1 - time.monotonic()))
        frame = sample(engine, targets)
        save(directory / f"{name}-{tick:02}.json", frame)
        frames.append(frame)
        guard(frame, before=name == "before")
        if client and tick < INTERVALS:
            client.request(f"listing-{tick}", 200)
            client.request(f"checkout-{tick}", 201, stack.issue_key())
    result = summarize(frames)
    if stack:
        current = restarts(stack)
        save(directory / f"{name}-restarts.json", {"begin": previous, "end": current})
        require(previous == current, "A container restarted during measurement")
        result["restart_count"] = sum(row["count"] for row in current.values())
        require(not result["restart_count"] and not result["oom_kills"], "Restart or OOM kill")
        stack.check(False)
    save(directory / f"{name}.json", result)
    print(name, json.dumps(result, sort_keys=True), flush=True)
    return result


def database_sizes(stack):
    sizes = {}
    for owner, name in DATABASES.items():
        usage = stack.run("exec", "-T", "--user", "postgres", name, "du", "-sk", "/var/lib/postgresql/data")
        sizes[owner] = int(usage.split()[0]) * 1024
    return sizes


def measure(directory, engine):
    results = {"before": phase(directory, "before", engine, {})}
    with service_stack("gateway") as (run, _):
        stack = Trial(run, directory)
        guard(sample(engine, {}))
        client = Client(stack)
        with ExitStack() as session:
            targets = {}
            for name in sorted(TARGETS):
                targets[name] = session.enter_context(reader(
                    "exec", "-i", "--user", "65534:65534", stack.ids[name], "sh", "-euc", TARGET_SCRIPT))
            # Exclude CLI and shell startup from both measurement windows.
            guard(sample(engine, targets))
            results["idle"] = phase(directory, "idle", engine, targets, stack)
            results["functional"] = phase(directory, "functional", engine, targets, stack, client)
        results["postgres_bytes"] = database_sizes(stack)
        save(directory / "postgres-bytes.json", results["postgres_bytes"])
        stack.drain()
        restored = stack.maintain("restore")
        require(restored["changed"] == {"orders": INTERVALS, "authorizations": INTERVALS},
                "Unexpected order or payment count")
        results["requests"] = client.count
    results["after"] = phase(directory, "after", engine, {})
    return results


def replay(directory):
    """Rebuild the phase summaries from raw samples, even after an interrupted run."""
    output = {"status": "incomplete", "phases": {}}
    for name in ("before", "idle", "functional", "after"):
        files = sorted(directory.glob(f"{name}-[0-9][0-9].json"))
        if not files:
            continue
        require([f.name for f in files] == [f"{name}-{i:02}.json" for i in range(len(files))]
                and len(files) <= INTERVALS + 1, "Missing or unexpected sample")
        frames = [json.loads(f.read_bytes()) for f in files]
        active = name in ("idle", "functional")
        expected = TARGETS if active else set()
        require(all(set(f["targets"]) == expected for f in frames), "Wrong target set")
        result = summarize(frames) if len(frames) > 1 else {"samples": 1}
        marker = directory / f"{name}.json"
        if marker.is_file():
            require(len(frames) == INTERVALS + 1, "Truncated phase")
            if active:
                counts = json.loads((directory / f"{name}-restarts.json").read_bytes())
                require(counts["begin"] == counts["end"] and set(counts["end"]) == TARGETS,
                        "Restart data mismatch")
                result["restart_count"] = sum(row["count"] for row in counts["end"].values())
            require(json.loads(marker.read_bytes()) == result, "Phase summary mismatch")
        output["phases"][name] = {**result, "complete": marker.is_file()}
    require((directory / "machine.json").is_file(), "Missing machine description")
    blocked = directory / "blocked.json"
    if blocked.is_file():
        output.update(status="blocked", reason=json.loads(blocked.read_bytes())["reason"])
    elif (directory / "complete.json").is_file():
        phases = output["phases"]
        require(len(phases) == 4 and all(p["complete"] for p in phases.values()), "Missing phase")
        output["status"] = "complete"
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, help="Recompute a saved run offline")
    args = parser.parse_args()
    if args.report:
        report = replay(args.report)
        print(json.dumps(report, indent=2))
        return 0 if report["status"] == "complete" else 2
    directory = ROOT / "runs" / ("footprint-" + secrets.token_hex(12))
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    print("Local evidence:", directory, flush=True)
    info = metadata()
    save(directory / "machine.json", info)
    try:
        # Keep this observer present for every phase, including the two without a store.
        with reader("run", "--rm", "-i", "--network", "none", "--read-only",
                    "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user", "65534:65534",
                    "--entrypoint", "sh", info["observer_image"], "-euc", ENGINE_SCRIPT) as engine:
            sample(engine, {})
            results = measure(directory, engine)
    except Pressure as exc:
        save(directory / "blocked.json", {"reason": str(exc)})
        print("Measurement blocked:", exc)
        return 2
    save(directory / "complete.json", results)
    print("Functional resource check complete. Cluster capacity remains unverified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
