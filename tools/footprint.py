"""Read local host, Linux engine and individual cgroup v2 counters."""
from contextlib import contextmanager
import ctypes
import os
from pathlib import Path
import platform
import shutil
import subprocess
import time

from check_databases import require
from local_env import ROOT


MIB = 1024 ** 2
GIB = 1024 ** 3


def cpu_times(fields):
    # Exclude guest fields already charged to user and nice. Treat iowait as idle.
    times = list(map(int, fields[:8]))
    require(len(times) == 8, "Missing Linux CPU fields")
    total = sum(times)
    return total, total - times[3] - times[4]


def windows():
    class Memory(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                    ("total", ctypes.c_uint64), ("available", ctypes.c_uint64),
                    ("rest", ctypes.c_uint64 * 5)]

    memory = Memory()
    memory.length = ctypes.sizeof(memory)
    idle, kernel, user = (ctypes.c_uint64() for _ in range(3))
    api = ctypes.windll.kernel32
    if not api.GlobalMemoryStatusEx(ctypes.byref(memory)) or not api.GetSystemTimes(
            ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        raise ctypes.WinError()
    total = kernel.value + user.value
    return memory.total, memory.available, total, total - idle.value


def host():
    if platform.system() == "Windows":
        ram, available, total, busy = windows()
        system = Path(os.environ["SystemRoot"]).anchor
    else:
        require(platform.system() == "Linux", "Use a Windows or Linux host")
        info = {line.split(":")[0]: int(line.split()[1]) * 1024
                for line in Path("/proc/meminfo").read_text().splitlines()}
        ram, available = info["MemTotal"], info["MemAvailable"]
        total, busy = cpu_times(Path("/proc/stat").read_text().splitlines()[0].split()[1:])
        system = "/"
    return {"ram": ram, "available": available, "total": total, "busy": busy,
            "system_free": shutil.disk_usage(system).free, "work_free": shutil.disk_usage(ROOT).free}


# One unprivileged shell per target. No Docker socket, host mounts or shared
# cgroup namespace. Read shell builtins keep per-sample overhead small.
TARGET_SCRIPT = """
cd /sys/fs/cgroup
while read -r tick; do
    read -r up rest < /proc/uptime
    read -r memory < memory.current
    read -r swap < memory.swap.current
    while read -r name value; do
        case "$name" in
            usage_usec) usage=$value ;;
            nr_throttled) throttled=$value ;;
            throttled_usec) duration=$value ;;
        esac
    done < cpu.stat
    while read -r name value; do
        case "$name" in oom_kill) kills=$value ;; esac
    done < memory.events
    echo "$up $memory $swap $usage $throttled $duration $kills"
done
"""

ENGINE_SCRIPT = """
while read -r tick; do
    read -r label user nice system idle wait irq soft steal rest < /proc/stat
    disk=$(df -Pk / | awk 'END {print $4}')
    while read -r name value rest; do
        case "$name" in
            MemTotal:) ram=$value ;;
            MemAvailable:) available=$value ;;
            SwapTotal:) capacity=$value ;;
            SwapFree:) free=$value ;;
        esac
    done < /proc/meminfo
    while read -r name value; do
        case "$name" in pswpin) pin=$value ;; pswpout) pout=$value ;; esac
    done < /proc/vmstat
    echo "$user $nice $system $idle $wait $irq $soft $steal $disk $ram $available $capacity $free $pin $pout"
done
"""


@contextmanager
def reader(*args):
    with subprocess.Popen(["docker", *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        try:
            yield proc
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                raise
            require(proc.returncode == 0, "Docker counter reader failed")


def engine_fields(line):
    values = list(map(int, line.split()))
    total, busy = cpu_times(values[:8])
    disk, ram, available, capacity, free, pin, pout = values[8:]
    require(0 < available <= ram and 0 <= free <= capacity and disk > 0, "Invalid engine counters")
    return {"total": total, "busy": busy, "disk_free": disk * 1024, "ram": ram * 1024,
            "available": available * 1024, "swap_total": capacity * 1024,
            "swap": (capacity - free) * 1024, "swap_in_pages": pin, "swap_out_pages": pout}


def target_fields(line):
    uptime, *values = line.split()
    memory, swap, usage, throttled, duration, kills = map(int, values)
    return {"uptime": float(uptime), "memory": memory, "swap": swap, "usage_us": usage,
            "throttled": throttled, "throttled_us": duration, "oom_kills": kills}


def sample(engine, targets):
    start = time.monotonic()
    for proc in (engine, *targets.values()):
        proc.stdin.write(b"sample\n")
        proc.stdin.flush()
    local = host()
    linux = engine_fields(engine.stdout.readline())
    rows = {name: target_fields(proc.stdout.readline()) for name, proc in targets.items()}
    return {"time": start, "span_s": time.monotonic() - start,
            "host": local, "engine": linux, "targets": rows}


def delta(rows, name):
    values = [r[name] for r in rows]
    require(values == sorted(values), f"Counter reset: {name}")
    return values[-1] - values[0]


def cpu_percent(rows):
    elapsed = delta(rows, "total")
    busy = delta(rows, "busy")
    require(0 <= busy <= elapsed and elapsed > 0, "Invalid CPU interval")
    return round(100 * busy / elapsed, 2)


def summarize(frames):
    require(len(frames) >= 2, "Insufficient samples")
    names = set(frames[0]["targets"])
    require(all(set(f["targets"]) == names for f in frames), "Target set changed")
    hosts = [f["host"] for f in frames]
    engines = [f["engine"] for f in frames]
    result = {"seconds": round(delta(frames, "time"), 3), "samples": len(frames),
              "max_span_s": round(max(f["span_s"] for f in frames), 3),
              "host_cpu_pct": cpu_percent(hosts), "engine_cpu_pct": cpu_percent(engines),
              "host_available_min": min(h["available"] for h in hosts),
              "engine_available_min": min(e["available"] for e in engines),
              "work_free_min": min(h["work_free"] for h in hosts),
              "system_free_min": min(h["system_free"] for h in hosts),
              "engine_disk_free_min": min(e["disk_free"] for e in engines),
              "engine_swap_max": max(e["swap"] for e in engines),
              "swap_in_pages": delta(engines, "swap_in_pages"),
              "swap_out_pages": delta(engines, "swap_out_pages")}
    if not names:
        return result
    cores = 0.0
    for name in names:
        rows = [f["targets"][name] for f in frames]
        elapsed = delta(rows, "uptime")
        require(elapsed > 0, "Missing cgroup interval")
        cores += delta(rows, "usage_us") / (elapsed * 1_000_000)
    result["stack_cpu_cores"] = round(cores, 4)
    for field in ("memory", "swap"):
        result["stack_" + field + "_max"] = max(
            sum(row[field] for row in f["targets"].values()) for f in frames)
    for field in ("throttled", "throttled_us", "oom_kills"):
        result[field] = sum(delta([f["targets"][name] for f in frames], field) for name in names)
    return result
