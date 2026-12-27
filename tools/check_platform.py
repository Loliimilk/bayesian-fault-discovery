"""Read-only, independent checks for Linux clients, host, Docker and an existing Kind cluster."""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import platform
import re
import time

from check_env import CheckError, read
from footprint import GIB, MIB, host
from toolchain import BIN, architecture, expect, pins, verify


CONTEXT = "kind-bfd-lab"
CLOCK_LIMIT = 5.0
SAMPLES = 9


def clock(label, remote):
    # The remote sample happened somewhere inside this local interval.
    start = time.monotonic()
    before = time.time()
    value = remote()
    after = time.time()
    elapsed = time.monotonic() - start
    if after < before or abs((after - before) - elapsed) > 0.25:
        raise CheckError("Local wall clock changed during comparison")
    bound = max(abs(value - before), abs(value - after))
    if not bound <= CLOCK_LIMIT:
        raise CheckError(f"{label} clock bound {bound:.3f}s exceeds {CLOCK_LIMIT:g}s or call was too slow")
    print(f"{label} clock difference bounded by {bound:.3f}s")
    return value


def windows(script):
    return read(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                "Check Windows interop from WSL")


def windows_resources():
    values = windows(
        "$os = Get-CimInstance Win32_OperatingSystem; "
        "$drive = [System.IO.DriveInfo]::new($os.SystemDrive); "
        "Write-Output $os.FreePhysicalMemory $drive.AvailableFreeSpace"
    ).split()
    memory, free = map(int, values)
    return memory * 1024, free


def minimum(label, value, floor):
    print(f"{label} {value / MIB:.1f} MiB available, minimum {floor / MIB:.0f} MiB")
    return value >= floor


def check_host():
    wsl = "microsoft" in platform.release().lower()
    if wsl:
        clock("WSL to Windows", lambda: int(windows("[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()")) / 1000)
    else:
        synced = read(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                      "Cannot confirm Linux time synchronization")
        expect("Linux time synchronization", synced, "yes")
        print("Linux reports synchronized time")
    rows = []
    for _ in range(SAMPLES):
        started = time.monotonic()
        local = host()
        row = {"Linux memory": local["available"], "Linux root disk": local["system_free"],
               "Workspace disk": local["work_free"]}
        if wsl:
            row["Windows memory"], row["Windows system disk"] = windows_resources()
        rows.append(row)
        if len(rows) < SAMPLES:
            time.sleep(max(0, 1 - (time.monotonic() - started)))
    print(f"Minimum across {len(rows)} samples")
    limits = {name: 2 * GIB for name in rows[0]}
    if wsl:
        limits["Linux memory"] = 1536 * MIB
    results = [minimum(name, min(r[name] for r in rows), floor) for name, floor in limits.items()]
    if not all(results):
        raise CheckError("Insufficient local headroom. Keep the cluster stopped.")


def docker_time(raw):
    # Docker returns RFC 3339 with variable fractional precision.
    normalized = re.sub(r"\.(\d+)", lambda m: "." + m[1][:6].ljust(6, "0"), raw)
    stamp = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise CheckError("Docker timestamp lacks a UTC offset")
    return stamp.timestamp()


def check_engine(p, context):
    if os.environ.get("DOCKER_HOST"):
        raise CheckError("DOCKER_HOST overrides the socket. Use an explicit local Docker context.")
    hint = f"Cannot verify Docker Engine {p['DOCKER_ENGINE_VERSION']}. Check the active context and daemon"
    selected = read(["docker", "context", "show"], hint)
    expect("Docker context", selected, context)
    endpoint = read(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}", context], hint)
    if not endpoint.startswith("unix:///") or not endpoint.removeprefix("unix:///"):
        raise CheckError("Expected a local Unix socket")
    base = ["docker", "--context", context]
    raw = read([*base, "version", "--format", "{{.Server.Version}} {{.Server.Os}}/{{.Server.Arch}}"], hint)
    version, arch = raw.split()
    expect("Docker Engine", version, p["DOCKER_ENGINE_VERSION"])
    expect("Docker platform", arch, "linux/amd64")
    print("Docker Engine", version, arch, "context", selected)
    clock("Docker to Linux", lambda: docker_time(read(
        [*base, "info", "--format", "{{.SystemTime}}"], hint)))


def check_node(p, nodes):
    if len(nodes) != 1:
        raise CheckError(f"Expected one Kind node, found {len(nodes)}")
    node = nodes[0]
    expect("Node name", node["metadata"]["name"], "bfd-lab-control-plane")
    info = node["status"]["nodeInfo"]
    expect("Node platform", info["operatingSystem"] + "/" + info["architecture"], "linux/amd64")
    expect("Kubelet", info["kubeletVersion"], p["KUBERNETES_VERSION"])
    ready = [c["status"] for c in node["status"]["conditions"] if c["type"] == "Ready"]
    expect("Node Ready", ready, ["True"])
    if node["metadata"].get("deletionTimestamp") or node.get("spec", {}).get("unschedulable"):
        raise CheckError("Node is being removed or is unschedulable")


def check_cluster(p, config):
    if not config.is_file() or config.is_symlink():
        raise CheckError("Supply the dedicated regular kubeconfig file for kind-bfd-lab")
    verify(p)
    base = [str(BIN / "kubectl"), "--kubeconfig", str(config.resolve()), "--context", CONTEXT,
            "--request-timeout=8s"]

    def query(*args):
        return json.loads(read([*base, *args], "Check the dedicated kind-bfd-lab cluster"))

    view = query("config", "view", "--minify", "-o", "json")
    expect("Kubernetes context", view["current-context"], CONTEXT)
    cluster, = view["clusters"]
    expect("Cluster name", cluster["name"], CONTEXT)
    endpoint = cluster["cluster"]
    if (not re.fullmatch(r"https://127\.0\.0\.1:[0-9]{1,5}", endpoint["server"])
            or not endpoint.get("certificate-authority-data")
            or endpoint.get("proxy-url") or endpoint.get("insecure-skip-tls-verify")):
        raise CheckError("Expected a TLS-verified Kind API on IPv4 loopback")
    user, = view["users"]
    if set(user["user"]) != {"client-certificate-data", "client-key-data"}:
        raise CheckError("Expected embedded Kind client credentials")
    version = query("get", "--raw=/version")["gitVersion"]
    expect("Kubernetes API", version, p["KUBERNETES_VERSION"])
    check_node(p, query("get", "--raw=/api/v1/nodes")["items"])
    print(CONTEXT, version, "one ready Linux amd64 node")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("ready", help="Check an idle store and its monitor without starting a trial").add_argument(
        "--context", required=True, help="Expected active local Docker context")
    modes.add_parser("tools")
    modes.add_parser("host")
    modes.add_parser("engine").add_argument("--context", required=True)
    modes.add_parser("cluster").add_argument("--kubeconfig", required=True, type=Path)
    args = parser.parse_args()
    try:
        if args.mode == "ready":
            from check_readiness import preflight
            preflight(args.context)
            print("Store readiness check passed")
            return 0
        architecture()
        p = pins()
        if args.mode == "tools":
            verify(p)
        elif args.mode == "host":
            check_host()
        elif args.mode == "engine":
            check_engine(p, args.context)
        else:
            check_cluster(p, args.kubeconfig)
    except (CheckError, OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        print("Check failed.", exc if isinstance(exc, CheckError) else "Unavailable or malformed platform data")
        return 1
    print(args.mode, "check passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
