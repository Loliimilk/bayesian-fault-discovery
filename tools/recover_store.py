"""Restore only reconciled, captured checkout rows in the owned Kind store."""
from contextlib import contextmanager, ExitStack
from copy import deepcopy
from hashlib import sha256
import json
from uuid import UUID

from bootstrap_kind import CONTEXT, NAMESPACE, require
from cooldown import checkout_keys
from kind_postgres import HOSTS
from reconcile_orders import reconcile
import record_run as rr
import trial_sql
import trial_store as data
from order import confirmation


# The pinned PostgreSQL container uses peer authentication on its local socket.
PSQL = """
if [ "$(id -un)" = postgres ]; then exec psql "$@"; fi
if command -v su-exec >/dev/null; then exec su-exec postgres psql "$@"; fi
exec gosu postgres psql "$@"
"""


def evidence(store, run_id, head, archive_sha256):
    """Bind the issued keys to independently retained run and capture digests."""
    manifest, receipt, _ = rr.verify(run_id, head)
    require(receipt and receipt["passed"] is True and receipt["stage_sha256"] == head
            and rr.source() == manifest["source"], "Invalid recovery admission")
    root = rr.safe_path(rr.ROOT, "runs/load/" + run_id)
    raw = rr.safe_path(root, "archive.json").read_bytes()
    require(sha256(raw).hexdigest() == archive_sha256, "Unverified capture archive")
    archive = json.loads(raw)
    capture = archive["capture_id"]
    require(archive["version"] == 1 and archive["run_id"] == run_id and archive["readiness_sha256"] == head
            and str(UUID(capture)) == capture, "Unexpected run or capture")

    def read(name):
        raw = rr.safe_path(root, name).read_bytes()
        require(sha256(raw).hexdigest() == archive["files"][name], "Changed recovery evidence")
        return raw

    initial = json.loads(read("initial.json"))
    context = json.loads(read("context.json"))
    require(context["namespace_uid"] == store.uid and context["manifest_sha256"] == manifest["manifest_sha256"]
            and context["run_id"] == run_id and context["generator"]["uid"] == capture
            and context["generator"]["exit_code"] == 0 and initial["node"] == context["node_uid"]
            and initial["targets"] == context["before"] == context["after"]
            and initial["bindings"] == context["bindings_before"] == context["bindings_after"],
            "Unverified generator or changed store")
    if any(manifest["delays_ms"]):
        seal = rr.safe_path(rr.ROOT, f"runs/delays/{run_id}/complete.json")
        require(json.loads(seal.read_bytes()) == {"run_id": run_id, "removed": True},
                "Unconfirmed network cleanup")
    return initial, checkout_keys(run_id, capture, read(capture + ".events.jsonl").splitlines())


@contextmanager
def locked(store, expected):
    with ExitStack() as stack:
        queries, versions = {}, {}
        for owner, tables in expected.items():
            command = [*store.lab.kubectl, "--context", CONTEXT, "-n", NAMESPACE, "exec", "-i",
                       HOSTS[owner] + "-0", "-c", "postgres", "--", "sh", "-ec", PSQL, "psql"]
            queries[owner], versions[owner] = stack.enter_context(
                trial_sql.locked_psql(command, owner, tables, allow_reads=True))
        require(len({UUID(v) for ids in versions.values() for v in ids.values()}) == 10,
                "Reused migration identity")
        yield queries, versions


def snapshot(queries, expected):
    return {name: trial_sql.read(queries[name], tables) for name, tables in expected.items()}


def review(state, keys, acknowledged, expected, manifest):
    """Do not repair or remove foreign records, including rows with an invented iteration."""
    data.verify(state, expected, manifest, references_only=True)
    orders = data.index("orders", state["order"]["orders"])
    payments = data.index("authorizations", state["payment"]["authorizations"])
    require(payments.keys() <= orders.keys() and all(key in keys for key, in orders)
            and all((key,) in orders for key in acknowledged), "Foreign, orphaned or missing checkout")
    projected = deepcopy(state)
    pending = []
    for row in projected["order"]["orders"]:
        key = row["idempotency_key"]
        if row["status"] == "pending":
            require((key,) in payments and all(row[k] is None for k in
                    ("authorization_id", "http_status", "response")), "Unverified pending order")
            row.update(status="confirmed", authorization_id=payments[key,]["authorization_id"],
                       http_status=201, response=confirmation(row["order_id"], row["quote"]))
            pending.append(key)
        require(key not in acknowledged or row["status"] == "confirmed", "Missing confirmed order")
    data.audit(projected, keys, manifest["checkout"])
    return sorted(pending), projected


def settle(store, targets, pending):
    for key in pending:
        changes = json.loads(store.run_in(targets, "order", "recovery.py", stdin=rr.encode(key)))
        require(changes == {"recovered": 1}, "Order recovery did not confirm the stored authorization")

    def read(action, flag, owner, *args):
        require((action, flag, args) == ("exec", "-T", ("python", "-B", "journal_audit.py"))
                and owner in data.JOURNALS, "Unexpected journal command")
        return store.run_in(targets, owner, "journal_audit.py")

    report = reconcile(read)
    require(report["settled"], "Order and payment journals disagree")
    return report


def restore(store, issued, quiet, save, after_lookup):
    """Caller holds the lab lock and has stopped the generator. Never retry a partial commit."""
    keys, acknowledged = issued
    expected, manifest = data.baseline()
    targets = quiet()
    with locked(store, expected) as (queries, versions):
        before = snapshot(queries, expected)
        save("before", {"state": before, "versions": versions, "issued": sorted(keys),
                        "acknowledged": sorted(acknowledged), "fixture": manifest["snapshot_sha256"]})
        pending, projected = review(before, keys, acknowledged, expected, manifest)

    # No SQL locks across the read-only Payment lookup and conditional Order update.
    quiet()
    report = settle(store, targets, pending)
    save("reconciled", {"recovered": pending, "audit": report})
    if pending:
        after_lookup(len(pending))
    quiet()
    with locked(store, expected) as (queries, current):
        require(current == versions, "Database replaced during reconciliation")
        state = snapshot(queries, expected)
        audit, changes = data.plan(state, expected, "restore", keys, manifest["checkout"])
        confirmed = {r["idempotency_key"] for r in state["order"]["orders"] if r["status"] == "confirmed"}
        require(acknowledged <= confirmed and set(changes) <= set(data.JOURNALS.values())
                and all(audit[k] == report[k] for k in data.JOURNALS), "Unverified restore plan")
        require(all(rr.encode(state[k]) == rr.encode(projected[k]) for k in data.JOURNALS),
                "Late journal change")
        save("export", {"state": state, "audit": audit, "versions": versions})
        quiet()
        trial_sql.apply(queries, expected, changes, "restore")
        data.verify(snapshot(queries, expected), expected, manifest)
        for owner, table in data.JOURNALS.items():
            if table in changes:
                require(queries[owner]("COMMIT; SELECT to_json(true);") is True, "Commit not confirmed")
                save("commit-" + owner, {"removed": len(changes[table])})

    quiet()
    with locked(store, expected) as (queries, current):
        require(current == versions, "Database replaced after restore")
        hashes = data.verify(snapshot(queries, expected), expected, manifest)
    save("restored", {"hashes": hashes, "versions": versions})
    return hashes
