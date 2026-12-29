"""Preview, rehearse or run one balanced study. No implicit live mode or retries."""
import argparse
import json
import re
import subprocess
import sys
from uuid import uuid4

from bootstrap_kind import NAMESPACE, CheckError, locked_lab, require
import comparison_plan as cp
from fault_discovery.fault_space import DelayCommand
from inspect_space import store_space
import guarded_trial as gt
import optimizer_job
import rank_targets
import record_run as rr
from run_optimizer import review
import search_campaign as campaign


def _directory(digest):
    require(re.fullmatch("[0-9a-f]{64}", digest), "Expected a comparison SHA-256")
    return rr.safe_path(rr.ROOT, "runs/comparisons/" + digest)


def _read(folder, name):
    return json.loads(rr.safe_path(folder, name + ".json").read_bytes())


def simulate(plan, block):
    """Trace choices using a constant artificial score. No admission or measurement."""
    require(1 <= block <= plan["blocks"], "Block outside the schedule")
    arms = []
    for row in plan["rows"]:
        if row["block"] != block:
            continue
        search = cp.fresh_search(plan, row)
        steps = [dict(role="opening", debit=0)]
        for i in range(plan["budget"]):
            decision = search.suggest()
            steps.append(dict(role="fault", debit=1, phase=decision.phase,
                              command_id=decision.command.command_id))
            search.observe(decision.command, 0.0, run_id=f"synthetic-{row['arm']}-{i}")
        require(search.suggest() is None, "Rehearsal exceeded the assigned budget")
        steps.append(dict(role="closing", debit=0))
        arms.append(dict(arm=row["arm"], steps=steps, spent=len(search.attempts)))
    return dict(synthetic_only=True, comparison_eligible=False, artificial_deviation=0.0,
                block=block, arms=arms)


def _pending(folder, config, budget):
    """Reconcile the latest expected step against durable receipts and the export."""
    last = None
    for index in range(budget + 2):
        role = "opening" if index == 0 else "closing" if index == budget + 1 else "fault"
        step = rr.safe_path(folder, f"{index:04d}-{role}")
        if step.exists():
            last = (index, role, step)
    if last is None:
        return dict(state="no_step")
    index, role, step = last
    if not (step / "decision.json").is_file():
        return dict(state="decision_not_published", role=role, index=index)
    decision = _read(step, "decision")
    run_id = decision["run_id"]
    manifest, receipt, head = rr.verify(run_id)
    command = DelayCommand(store_space(), tuple(manifest["delays_ms"]))
    require(decision["role"] == role and decision["command_id"] == command.command_id
            and decision["delays_ms"] == manifest["delays_ms"] and manifest["source"] == config["source"]
            and manifest["seed"] == config["seed"] and bool(command.active_count) == (role == "fault"),
            "Expected decision differs from the trial manifest")
    start = campaign._start_state(run_id)
    debit = 0 if role != "fault" else None if start == "unknown" else int(start == "confirmed")
    report = dict(role=role, index=index, run_id=run_id, command_id=command.command_id,
                  start=start, debit=debit, state="no_verified_export")
    verified = _read(step / "optimizer", "verified")
    require(verified["command_id"] == command.command_id, "Decision differs from optimizer export")
    attempt = rr.safe_path(rr.ROOT, "runs/attempts/" + run_id)
    exported = rr.safe_path(rr.ROOT, "runs/load/" + run_id + "/archive.json")
    if not (attempt / "archive.json").is_file():
        if exported.exists():
            report["state"] = "export_without_receipt"
        return report
    require(receipt and receipt["passed"] and _read(step, "admission")["readiness_sha256"] == head,
            "Unconfirmed readiness for exported trial")
    intent = _read(attempt, "plan")
    require(intent["manifest"] == manifest and intent["readiness_sha256"] == head,
            "Guarded attempt differs from the expected trial")
    digest = _read(attempt, "archive")["archive_sha256"]
    archive = gt.replay(run_id, head, digest)
    score = archive["score"]
    require(score["run_id"] == run_id and score["manifest_sha256"] == manifest["manifest_sha256"]
            and archive["archive_sha256"] == digest, "Foreign export")
    report.update(state="export_verified_recovery_unconfirmed", archive_sha256=digest)
    if (attempt / "result.json").is_file():
        result = _read(attempt, "result")
        campaign._verify_result(run_id, command, manifest, result, archive)
        recovery = _read(attempt, "recovery")
        require(start == "confirmed" and recovery["run_id"] == run_id and recovery["archive_sha256"] == digest,
                "Unconfirmed recovery record")
        if (step / "receipt.json").is_file():
            require(_read(step, "receipt") == result, "Foreign search receipt")
        report.update(state="recovered", review_required=result["review_required"])
    return report


def inspect(digest):
    """Read-only status for a stopped comparison. Never authorize another submission."""
    root = _directory(digest)
    plan = _read(root, "schedule")
    require(rr.digest(plan) == digest, "Schedule changed")
    environment = _read(root, "environment")
    completed = 0
    status = dict(schedule_sha256=digest, automatic_retry=False, planned=plan["planned"])
    for index, row in enumerate(plan["rows"], 1):
        slot = rr.safe_path(root, f"{index:04d}")
        if not (slot / "expected.json").is_file():
            status.update(state="no_search_intent", next_row=row)
            break
        expected = _read(slot, "expected")
        search_id = expected["search_id"]
        require(expected["row"] == row and expected["schedule_sha256"] == digest
                and re.fullmatch(rr.FIELDS["run_id"]["pattern"], search_id), "Unexpected search intent")
        folder = rr.safe_path(rr.ROOT, "runs/searches/" + search_id)
        if not (folder / "search.json").is_file():
            status.update(state="search_not_published", expected=expected)
            break
        config = _read(folder, "search")
        require(config["comparison"]["row"] == row and config["comparison"]["schedule_sha256"] == digest
                and config["comparison"]["search_id"] == search_id
                and config["source"] == environment["source"] and config["namespace_uid"] == environment["namespace_uid"]
                and config["policy"] == ("bo" if row["arm"] == "filtered" else row["arm"])
                and config["policy_seed"] == row["policy_seed"]
                and config["budget"] == plan["budget"] and config["seed"] == row["seed"]
                and config["targets"] == row["targets"], "Foreign comparison search")
        if (slot / "summary.json").is_file():
            summary = _read(slot, "summary")
            require(summary["search_id"] == search_id and summary == _read(folder, "summary"),
                    "Search summary mismatch")
            if summary["comparison_eligible"]:
                completed += 1
                continue
        status.update(state="review", expected=expected, latest=_pending(folder, config, plan["budget"]))
        break
    else:
        status["state"] = "missing_summary"
        if (root / "summary.json").is_file():
            end = _read(root, "summary")
            require(end["schedule_sha256"] == digest and end["complete"] is True
                    and end["eligible_searches"] == completed, "Comparison summary mismatch")
            status["state"] = "complete"
    return dict(status, eligible_searches=completed)


def execute(plan, digest, *, context, opt_in, confirm):
    require(digest == rr.digest(plan), "Review the exact comparison plan before execution")
    require(context and opt_in == NAMESPACE and confirm == "create-and-restore-test-orders",
            "Live comparison requires explicit lab and test-order consent")
    graph = plan["control_graph"]
    if plan["study"] == "graph":
        require(graph and graph["ranking"]["source"]["kind"] == "control",
                "Live graph study needs a verified control")
    root = _directory(digest)
    with locked_lab(context, check_resources=True, existing_only=True) as lab:
        gt.check_previous()
        campaign.check_searches()
        source, uid = rr.source(), lab.run("status")
        if graph:
            origin = graph["ranking"]["source"]
            run_id = origin["run_id"]
            checked = rank_targets.control(run_id, origin["archive_sha256"], origin["graph_sha256"])
            require(rr.digest(rank_targets.rank(*checked)) == rr.digest(graph["ranking"]),
                    "Graph selection changed since preview")
            manifest, _, _ = rr.verify(run_id)
            receipt = _read(rr.safe_path(rr.ROOT, "runs/attempts/" + run_id), "result")
            require(manifest["source"] == source and receipt["run_id"] == run_id
                    and receipt["archive_sha256"] == origin["archive_sha256"]
                    and receipt["control_pass"] is True and receipt["recovered"] is True
                    and receipt["review_required"] is False, "Expected a recovered control on this revision")
        require(not root.exists(), "Plan already opened. Inspect the existing comparison")
        root.mkdir(mode=0o700, parents=True, exist_ok=False)
        gt.write(root, "schedule", plan)
        gt.write(root, "environment", dict(source=source, namespace_uid=uid, utc=rr.utc()))
        optimizer = optimizer_job.Optimizer()
        completed = 0
        for index, row in enumerate(plan["rows"], 1):
            slot = root / f"{index:04d}"
            search_id = uuid4()
            expected = dict(schedule_sha256=digest, row=row, search_id=str(search_id))
            gt.write(slot, "expected", expected)
            print(json.dumps(expected), file=sys.stderr, flush=True)
            binding = dict(expected, study=plan["study"],
                           topology_sha256=graph["ranking"]["topology_sha256"] if graph else None)
            summary = campaign.run_locked(
                lab, cp.fresh_search(plan, row), seed=row["seed"], review=review, opt_in=opt_in,
                confirm=confirm, optimizer=optimizer, revision=source, uid=uid, search_id=search_id,
                comparison=binding)
            gt.write(slot, "summary", summary)
            if not summary["comparison_eligible"]:
                break
            require(summary["spent"] == plan["budget"] and summary["usable"] == plan["budget"]
                    and summary["controls"] == {"opening": True, "closing": True},
                    "Incomplete search cannot advance the comparison")
            completed += 1
        result = dict(schedule_sha256=digest, eligible_searches=completed, utc=rr.utc(),
                      complete=completed == len(plan["rows"]))
        gt.write(root, "summary", result)
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preview", action="store_true")
    mode.add_argument("--simulate-block", type=int, metavar="N")
    mode.add_argument("--execute", metavar="PLAN_SHA256")
    mode.add_argument("--inspect", metavar="PLAN_SHA256")
    parser.add_argument("--study", choices=tuple(cp.STUDIES))
    parser.add_argument("--blocks", type=int)
    parser.add_argument("--budget", type=int)
    parser.add_argument("--master-seed", type=int)
    parser.add_argument("--control", nargs=3, metavar=("RUN_ID", "ARCHIVE_SHA256", "GRAPH_SHA256"))
    parser.add_argument("--context")
    parser.add_argument("--opt-in", choices=[NAMESPACE])
    parser.add_argument("--confirm", choices=["create-and-restore-test-orders"])
    args = parser.parse_args(argv)
    options = (args.study, args.blocks, args.budget, args.master_seed)
    live = (args.context, args.opt_in, args.confirm)
    if args.execute is None and any(x is not None for x in live):
        parser.error("Live options require --execute")
    try:
        if args.inspect is not None:
            if args.control or any(x is not None for x in options):
                parser.error("Use --inspect with the plan digest alone")
            print(json.dumps(inspect(args.inspect), indent=2))
            return 0
        if None in options:
            parser.error("Supply --study, --blocks, --budget and --master-seed")
        plan = cp.schedule(args.study, blocks=args.blocks, budget=args.budget,
                           master_seed=args.master_seed, control=args.control)
        if args.preview:
            result = dict(plan_only=True, schedule_sha256=rr.digest(plan), schedule=plan)
        elif args.simulate_block is not None:
            result = simulate(plan, args.simulate_block)
        else:
            result = execute(plan, args.execute, context=args.context, opt_in=args.opt_in, confirm=args.confirm)
        print(json.dumps(result, indent=2))
        return 0 if result.get("complete", True) else 1
    except (CheckError, EOFError, OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError) as error:
        print("Comparison stopped.", str(error) if isinstance(error, CheckError) else type(error).__name__,
              file=sys.stderr)
        if args.execute:
            print("Inspect retained records before any further trial.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
