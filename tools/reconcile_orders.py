"""Compare owner snapshots after traffic drains. Optionally settle matching orders."""
import argparse
import json
from pathlib import Path
import re
import subprocess


ROOT = Path(__file__).resolve().parents[1]
FILES = ("compose.yaml", "compose.inventory.yaml", "compose.pricing.yaml",
         "compose.payment.yaml", "compose.order.yaml")


def compose(*args, stdin=None):
    files = [arg for path in FILES for arg in ("-f", path)]
    return subprocess.run(["docker", "compose", *files, *args], cwd=ROOT, input=stdin,
                          capture_output=True, check=True, timeout=300).stdout


def snapshot(run, owner):
    data = json.loads(run("exec", "-T", owner, "python", "-B", "journal_audit.py"))
    fields = {"authorized"} if owner == "payment" else {"checking", "pending", "failed", "confirmed"}
    if (not isinstance(data, dict) or data["owner"] != owner or not isinstance(data["counts"], dict)
            or set(data["counts"]) != fields
            or not all(type(v) is int and v >= 0 for v in data["counts"].values())
            or not re.fullmatch("[0-9a-f]{64}", data["digest"])):
        raise ValueError("Invalid journal summary")
    return data


def reconcile(run, apply=False, key=None):
    reasons = []
    changes = {}
    if key is not None and not apply:
        raise ValueError("A targeted repair requires --apply")
    if apply:
        changes = json.loads(run("exec", "-T", "order", "python", "-B", "recovery.py",
                                 stdin=json.dumps(key).encode()))
        if not isinstance(changes, dict) or not all(type(v) is int and v > 0 for v in changes.values()):
            raise ValueError("Invalid recovery result")
        if set(changes) - {"recovered", "confirmed", "failed"}:
            reasons.append("incomplete_recovery")

    orders = snapshot(run, "order")
    payments = snapshot(run, "payment")
    counts = orders["counts"]
    if counts["checking"] or counts["pending"]:
        reasons.append("unresolved_orders")
    if counts["confirmed"] != payments["counts"]["authorized"] or orders["digest"] != payments["digest"]:
        reasons.append("journal_mismatch")
    # Require two identical pairs for a pass. Traffic must already be stopped.
    if not reasons and (snapshot(run, "order") != orders or snapshot(run, "payment") != payments):
        reasons.append("journals_changed")
    return {"settled": not reasons, "reasons": reasons, "recovery": changes,
            "order": orders, "payment": payments}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Confirm matching pending orders")
    parser.add_argument("--key", help="Limit repairs to one key. The audit always covers both full journals.")
    args = parser.parse_args()
    if args.key is not None and not args.apply:
        parser.error("--key requires --apply")
    try:
        report = reconcile(compose, args.apply, args.key)
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
        print(json.dumps({"settled": False, "reasons": ["audit_unavailable"]}))
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0 if report["settled"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
