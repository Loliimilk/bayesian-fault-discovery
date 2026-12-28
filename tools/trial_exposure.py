"""Join the exact k6 pod to the delay journal. Replay without cluster access."""
from hashlib import sha256
import json

from bootstrap_kind import NODE, require
import network_state as ns
import record_run as rr
from fault_discovery.client_capture import VerifiedSpan


def read(plan, targets, generator_uid, namespace_uid, head):
    run_id = plan["run_id"]
    root = rr.safe_path(rr.ROOT, "runs/delays/" + run_id)
    names = sorted(p.name for p in root.iterdir())
    require(names == [f"{i:04d}.json" for i in range(len(names) - 1)] + ["complete.json"],
            "Incomplete delay journal")
    raw = [rr.safe_path(root, name).read_bytes() for name in names]
    rows = [json.loads(data) for data in raw]
    require(rows.pop() == {"run_id": run_id, "removed": True} and rows[-1]["event"] == "removed",
            "Missing removal receipt")
    admission, frozen = rows[:2]
    preview = frozen["plan"]
    require(admission["event"] == "admitted" and frozen["event"] == "plan"
            and admission["run_id"] == preview["run_id"] == run_id
            and admission["namespace_uid"] == preview["namespace_uid"] == namespace_uid
            and admission["readiness_sha256"] == head and admission["plan_sha256"] == rr.digest(preview)
            and frozen["targets"] == targets and preview["delays_ms"] == plan["delays_ms"],
            "Delay journal belongs to another admission")
    requests = {r["metadata"]["name"]: r for r in preview["resources"]}
    created = {r["resource"]["name"]: r["resource"] for r in rows if r["event"] == "created"}
    require(requests.keys() == created.keys() and len(requests) == sum(d > 0 for d in plan["delays_ms"]),
            "Missing injection receipt")
    joint, = [i for i, row in enumerate(rows) if row["event"] == "joint"]
    covered, = [i for i, row in enumerate(rows) if row["event"] == "covered"]
    first = rows[joint]["first_ms"]
    through = rows[covered]["through_ms"]
    require(joint < covered and rows[covered]["first_ms"] == first and through >= first + 50_000,
            "Incomplete joint exposure")
    owners = {item["name"]: item["uid"] for item in targets.values()}
    samples = []
    for row in [rows[joint - 1], *rows[joint + 1:covered]]:
        require(row["event"] == "sample" and row["generator_uid"] == generator_uid and not row["foreign"]
                and {p["name"]: p["uid"] for p in row["pods"]} == owners, "Unbound exposure sample")
        states = {ns.owner(state, owners): state for state in row["pod_network"]}
        active = {item["metadata"]["name"]: item for item in row["owned"]}
        require(active.keys() == requests.keys() and len(active) == len(row["owned"])
                and len(states) == len(row["pod_network"]), "Incomplete network sample")
        for name, request in requests.items():
            item = active[name]
            target = request["spec"]["selector"]["fieldSelectors"]["metadata.name"]
            state = states.pop(target)
            identity = [state["metadata"]["uid"], state["metadata"]["generation"]]
            require(ns.owned(item, request, created[name]["uid"]) and item["spec"] == request["spec"]
                    and item["metadata"]["generation"] == created[name]["generation"]
                    and not item["metadata"].get("deletionTimestamp")
                    and identity == rows[joint]["instances"][name] and ns.injected(item, request, state),
                    "Unverified joint sample")
        require(all(ns.empty(state) for state in states.values()), "Unrelated traffic rules")
        sample = {key: row[key] for key in ("before_ms", "after_ms", "monotonic_ms", "clock_bound_ms",
                                           "node_time_ms", "local_time_ms", "generator_uid")}
        samples.append(dict(sample, generator_count=1, node=NODE, chaos_absent=False,
                            target_uids={name: row["uid"] for name, row in targets.items()}))
    proof = dict(first_ms=first, through_ms=through, readiness_sha256=head,
                 plan_sha256=admission["plan_sha256"],
                 files={name: sha256(data).hexdigest() for name, data in zip(names, raw)})
    return proof, samples


def verify(plan, context):
    recorded = context["exposure"]
    proof, samples = read(plan, context["before"], context["generator"]["uid"],
                          context["namespace_uid"], recorded["readiness_sha256"])
    require(proof == recorded and samples == context["samples"], "Changed exposure evidence")
    return VerifiedSpan(proof["first_ms"], proof["through_ms"], True)
