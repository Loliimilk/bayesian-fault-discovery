"""Recovery timing and evidence gates. All times are monotonic milliseconds."""
from http.client import HTTPException
import json
from math import isfinite
import subprocess

from bootstrap_kind import CheckError, require
from kind_services import ROLES
import record_run as rr
import telemetry


INTERVAL = 5_000
SPAN = 60_000
COUNT = 13
DEADLINE = 180_000
RECHECK = 20_000
FRESH = 10_000


def checkout_keys(run_id, capture_id, lines):
    """Only starts witnessed by k6 can own a journal row, including late commits."""
    stream, = [s for s in rr.FIXED["streams"] if s["id"] == "checkout"]
    limit = stream["starts_per_second"] * stream["duration_s"]
    starts, terminals, confirmed = set(), set(), set()
    for line in lines:
        event = json.loads(line)
        require(event["run_id"] == run_id and event["capture_id"] == capture_id, "Foreign event")
        if event.get("operation") != "checkout" or event["type"] == "boundary":
            continue
        i = event["iteration"]
        require(type(i) is int and 0 <= i < limit, "Unexpected checkout iteration")
        key = f"{run_id}:checkout:{i}"
        if event["type"] == "start":
            require(key not in starts, "Repeated start")
            starts.add(key)
        else:
            require(event["type"] == "terminal" and key not in terminals, "Invalid terminal")
            terminals.add(key)
            if event["status"] == 201:
                confirmed.add(key)
    require(starts and starts == terminals, "Incomplete checkout evidence")
    return starts, confirmed


def activity(rows):
    require(set(rows) == set(ROLES), "Incomplete store activity")
    result = {}
    for name, row in rows.items():
        require(type(row["in_flight"]) is int and row["in_flight"] == 0
                and type(row["accepted"]) is int and row["accepted"] >= 0, "Busy or invalid API handler")
        result[name] = row["accepted"]
    return result


def freshness(targets, rows, end):
    """Use raw sample timestamps, including native kubelet timestamps."""
    report = telemetry.audit(targets, rows, end)
    require(not report["problems"] and len(report["series"]) == 57, "Incomplete monitoring window")
    ages = {}
    for row in report["series"]:
        age = (end - row["last"]) * 1000
        require(isfinite(age) and 0 <= age <= FRESH, "Stale monitoring sample")
        ages[row["target"] + "/" + row["metric"]] = age
    return ages


class Guard:
    """One-use permit. A successful wait alone never authorizes a launch."""
    def __init__(self, clock, sample, save):
        self.clock, self.sample, self.save = clock, sample, save
        self.ready = None
        self.used = False

    def observe(self, stage, attempt, deadline, reference):
        start = self.clock.tick()
        require(start <= deadline, "Recovery deadline reached")
        row = None
        try:
            row = self.sample()
            fingerprint = rr.digest(row["identity"])
            require(reference is None or reference == fingerprint, "Stability fingerprint changed")
            ages = row["ages_ms"]
            require(ages and all(type(age) in (float, int) and isfinite(age) and 0 <= age <= FRESH
                                 for age in ages.values()), "Expired observation")
            error = None
        except (CheckError, HTTPException, OSError, subprocess.SubprocessError, ValueError, KeyError,
                TypeError, IndexError, AttributeError) as exc:
            error = str(exc)[:180] if isinstance(exc, CheckError) else type(exc).__name__
            fingerprint = None
            if not isinstance(exc, CheckError):
                row = None
        stop = self.clock.tick()
        require(stop >= start, "Recovery clock reversed")
        if stop > deadline:
            error, fingerprint = "Deadline exceeded during observation", None
        self.save(f"{stage}-{attempt:03d}", {"start_ms": start, "end_ms": stop, "sample": row,
                                          "fingerprint": fingerprint, "error": error})
        return stop, fingerprint

    def wait(self):
        require(not self.used, "Guard already used")
        self.used = True
        origin = self.clock.tick()
        deadline = origin + DEADLINE
        previous = first = identity = None
        consecutive = attempt = 0
        while self.clock.tick() <= deadline:
            if previous is not None:
                pause = previous + INTERVAL - self.clock.tick()
                if pause > 0:
                    self.clock.wait(min(pause, deadline - self.clock.tick()))
                if self.clock.tick() > deadline or previous + INTERVAL > deadline:
                    break
                require(self.clock.tick() >= previous + INTERVAL, "Early or reversed recovery clock")
            attempt += 1
            previous, identity = self.observe("sample", attempt, deadline, identity)
            if identity is None:
                consecutive = 0
                continue
            if consecutive == 0:
                first = previous
            consecutive += 1
            if consecutive >= COUNT and previous - first >= SPAN:
                result = {"observations": attempt, "consecutive": consecutive,
                          "span_ms": previous - first, "elapsed_ms": previous - origin,
                          "fingerprint": identity}
                self.save("stable", result)
                require(self.clock.tick() <= deadline, "Stability proof expired")
                self.ready = previous, identity
                return result
        self.save("timeout", {"observations": attempt, "consecutive": consecutive})
        raise CheckError("Recovery did not stabilize within 180 seconds")

    def launch(self, start):
        require(self.ready is not None, "No unused stability proof")
        last, identity = self.ready
        self.ready = None
        deadline = last + RECHECK
        require(self.clock.tick() >= last, "Recovery clock reversed")
        _, fresh = self.observe("prelaunch", 1, deadline, identity)
        require(fresh == identity and self.clock.tick() <= deadline, "Prelaunch recheck failed or expired")
        return start()
