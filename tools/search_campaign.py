"""Locked, journaled measurements without automatic retry."""
from dataclasses import asdict
import json
import platform
from uuid import uuid4

import numpy as np
import scipy

from bootstrap_kind import NAMESPACE, check_host, locked_lab, require
import guarded_trial as gt
import plan_delay as pd
import record_run as rr
from fault_discovery.client_score import MIN_CONTROL_STARTS
from fault_discovery.search import ClientSearch


def _configuration(search, targets, revision, uid):
    params = search.params
    return dict(schema="search-v1", source=revision, namespace_uid=uid, created_utc=rr.utc(),
                python=platform.python_version(), numpy=np.__version__, scipy=scipy.__version__,
                profile=params.space.profile, target_order=params.space.target_order,
                graph=rr.FIXED["graph"], targets=targets, budget=search.budget, seed=search.seed,
                generator="PCG64", order=[c.command_id for c in search.order],
                lengths=params.lengths, noise_variance=params.noise_variance,
                overrides={c.command_id: v for c, v in params.overrides.items()})


def _control_pass(score):
    for name in ("browse", "checkout"):
        row = score["operations"][name]
        if not (row["V"] == 1 and row["K"] == 0 and row["D_op"] is not None
                and row["D_op"] <= 0 and row["Z"] == 0 and row["A"] >= MIN_CONTROL_STARTS):
            return False
    return True


def _verify_result(run_id, command, manifest, result, archive):
    score = archive["score"]
    fault = bool(command.active_count)
    require(result["run_id"] == score["run_id"] == run_id
            and result["archive_sha256"] == archive["archive_sha256"]
            and score["manifest_sha256"] == manifest["manifest_sha256"]
            and score["mode"] == ("fault" if fault else "control")
            and result["command_id"] == command.command_id and result["C"] == command.cost,
            "Foreign trial evidence")
    require(result["start"] == "confirmed" and result["recovered"] is True
            and type(result["budget_units"]) is int and result["budget_units"] == int(fault)
            and result["D"] == score["D"] and result["K"] == score["K"],
            "Invalid start, recovery, debit or score")
    passed = None if fault else _control_pass(score)
    review = score["D"] is None or passed is False or bool(archive["telemetry_problems"])
    require(result["control_pass"] is passed and result["review_required"] is review
            and (fault or score["control_client_pass"] is passed), "Inconsistent admission flags")


def _trial(lab, folder, config, run_id, command, review, opt_in, confirm):
    def preflight():
        check_host()
        uid = lab.run("status")
        require(uid == config["namespace_uid"], "Lab changed during search")
        gt.cr.verify_store(gt.Store(lab, uid, config["source"]["commit"], None))

    head = rr.record_readiness(run_id, preflight)
    manifest, receipt, _ = rr.verify(run_id, head)
    require(receipt and receipt["passed"] is True and manifest["source"] == config["source"]
            and manifest["delays_ms"] == list(command.delays_ms) and manifest["seed"] == config["seed"],
            "Trial differs from search decision")
    digest = None
    if command.active_count:
        preview = pd.preview_under_lock(lab, run_id, head, opt_in)
        gt.write(folder, "preview", preview)
        digest = preview["plan_sha256"]
        require(review(preview) == digest, "Delay preview not approved")
    require(lab.run("status") == config["namespace_uid"], "Store ownership changed")
    gt.write(folder, "admission", dict(readiness_sha256=head, plan_sha256=digest, utc=rr.utc()))
    result = gt.run_under_lock(lab, run_id, head, plan_sha256=digest, opt_in=opt_in, confirm=confirm)
    # Retain the controller return even when independent replay fails.
    gt.write(folder, "receipt", result)
    archive = gt.replay(run_id, head, result["archive_sha256"])
    _verify_result(run_id, command, manifest, result, archive)
    gt.write(folder, "outcome", dict(run_id=run_id, score=archive["score"],
                                     telemetry_problems=archive["telemetry_problems"], utc=rr.utc()))
    return result, archive


def _start_state(run_id):
    """Report only durable evidence. Submission intent alone cannot prove a debit."""
    attempt = rr.safe_path(rr.ROOT, "runs/attempts/" + run_id)
    for name in ("started", "result", "blocked"):
        path = rr.safe_path(attempt, name + ".json")
        if path.exists():
            row = json.loads(path.read_bytes())
            if row["run_id"] == run_id and row["start"] == "confirmed":
                return "confirmed"
            if not (name == "blocked" and row["run_id"] == run_id and row["start"] == "not_submitted"):
                return "unknown"
    if any((attempt / name).exists() for name in ("submission.json", "job.json")):
        return "unknown"
    return "not_submitted"


def check_searches():
    root = rr.safe_path(rr.ROOT, "runs/searches")
    if root.exists():
        for prior in root.iterdir():
            require(prior.is_dir() and not prior.is_symlink() and not (prior / "interrupted.json").exists()
                    and rr.safe_path(prior, "summary.json").is_file(), "Unfinished search requires review")
    return root


def _open(config):
    folder = check_searches() / str(uuid4())
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    gt.write(folder, "search", config)
    return folder


def run_control(context, *, optimizer, seed, opt_in, confirm):
    """Run one guarded zero-delay measurement without opening a search budget."""
    require(opt_in == NAMESPACE and confirm == "create-and-restore-test-orders",
            "Explicit trial opt-in required")
    require(type(seed) is int and 0 <= seed < 2**32, "Expected an unsigned 32-bit seed")
    space = pd.store_space()
    with locked_lab(context, check_resources=True, existing_only=True) as lab:
        gt.check_previous()
        check_searches()
        config = dict(source=rr.source(), namespace_uid=lab.run("status"), seed=seed)
        run_id = rr.initialize(seed, list(space.control.delays_ms))
        folder = rr.safe_path(rr.ROOT, "runs/optimizer-controls/" + run_id)
        command = optimizer(lab, folder, None, "control")
        require(command == space.control, "Only a zero-delay control is allowed")
        gt.write(folder, "decision", dict(run_id=run_id, role="control", command_id=command.command_id,
                                          delays_ms=command.delays_ms, spent=0, utc=rr.utc()))
        result, _ = _trial(lab, folder, config, run_id, command, None, opt_in, confirm)
        return result


def run(context, params, *, seed, budget, targets=None, review, opt_in, confirm, optimizer=None):
    """Run a new series. The reviewer must return each independently approved digest."""
    require(opt_in == NAMESPACE and confirm == "create-and-restore-test-orders" and callable(review),
            "Explicit trial opt-in and preview review required")
    space = pd.store_space()
    require(params.space == space, "Expected the store target registry")
    selected = space.selection(targets)
    search = ClientSearch(params, seed=seed, budget=budget, targets=selected)
    with locked_lab(context, check_resources=True, existing_only=True) as lab:
        gt.check_previous()
        config = _configuration(search, selected, rr.source(), lab.run("status"))
        folder = _open(config)
        passed = {"opening": None, "closing": None}
        pending = None
        reason = None
        try:
            roles = ["opening"] + ["fault"] * budget + ["closing"]
            for index, role in enumerate(roles):
                step = folder / f"{index:04d}-{role}"
                previous_model = search.first_model
                proposed = optimizer(lab, step, search, role) if optimizer else None
                decision = search.suggest() if role == "fault" else None
                require(role != "fault" or decision is not None, "Missing search decision")
                command = decision.command if decision else space.control
                require(optimizer is None or proposed == command, "Unverified optimizer decision")
                run_id = rr.initialize(seed, list(command.delays_ms))
                pending = (role, run_id)
                if previous_model is None and search.first_model is not None:
                    gt.write(folder, "first-model", asdict(search.first_model))
                gt.write(step, "decision", dict(run_id=run_id, role=role, utc=rr.utc(),
                         command_id=command.command_id, delays_ms=command.delays_ms,
                         spent=len(search.attempts), decision=asdict(decision) if decision else None))
                result, archive = _trial(lab, step, config, run_id, command, review, opt_in, confirm)
                if decision:
                    search.observe_trial(result, archive)
                else:
                    passed[role] = result["control_pass"] and not result["review_required"]
                pending = None
                if result["review_required"]:
                    reason = role + "_review"
                    break

            usable = len(search.observations)
            eligible = (passed["opening"] is True and passed["closing"] is True
                        and len(search.attempts) == budget and usable > 0)
            summary = dict(search_id=folder.name, controls=passed, spent=len(search.attempts),
                           usable=usable, breaches=sum(row.deviation > 0 for row in search.observations),
                           comparison_eligible=eligible, reason=reason, utc=rr.utc())
            gt.write(folder, "summary", summary)
            return summary
        except BaseException as error:
            # Never launch a closing control during unresolved cleanup.
            spent = {a.run_id for a in search.attempts}
            state = None
            if pending:
                role, run_id = pending
                try:
                    state = _start_state(run_id)
                except (OSError, ValueError, KeyError, TypeError):
                    state = "unknown"
                if role == "fault" and state == "confirmed":
                    spent.add(run_id)
            unresolved = pending is not None and pending[0] == "fault" and state == "unknown"
            try:
                gt.write(folder, "interrupted", dict(error=type(error).__name__, utc=rr.utc(),
                         pending=pending, start=state, confirmed_spent=len(spent),
                         spent=None if unresolved else len(spent),
                         comparison_eligible=False))
            except OSError:
                pass
            raise
