"""Bind a two-operation capture to observations taken while the generator ran."""

from hashlib import sha256

from .client_capture import VerifiedSpan, evaluate_capture


SAMPLE_MS = 5_000
MAX_POLL_MS = 4_000
CLOCK_BOUND_MS = 5_000


def _check(ok, reason):
    if not ok:
        raise ValueError(reason)


def _span(plan, context, script, *, fault=False):
    _check(len(plan["delays_ms"]) == 11 and any(plan["delays_ms"]) is fault, "incompatible observation mode")
    _check(context["run_id"] == plan["run_id"] and context["manifest_sha256"] == plan["manifest_sha256"]
           and context["script_sha256"] == sha256(script).hexdigest() == plan["generator"]["sha256"]
           and context["snapshot_sha256"] == plan["snapshot_sha256"], "trial input mismatch")
    generator = context["generator"]
    _check(generator["image"] == plan["configured"]["k6_image"] and generator["node"] == context["node"]
           and generator["job_uid"] == context["job_uid"] and generator["exit_code"] == 0
           and generator["image_id"] and generator["container_id"], "unverified generator")
    before = context["before"]
    _check(len(before) == 11 and set(plan["target_order"]) == set(before)
           and before == context["after"] and context["bindings_before"] == context["bindings_after"], "target identity changed")
    target_ids = {name: pod["uid"] for name, pod in before.items()}
    _check(len(set(target_ids.values())) == 11 and all(target_ids.values()), "invalid target UIDs")

    samples = context["samples"]
    _check(len(samples) >= 2, "missing observations")
    previous = None
    for sample in samples:
        _check(sample["target_uids"] == target_ids and sample["generator_uid"] == generator["uid"]
               and sample["node"] == generator["node"] and sample["generator_count"] == 1
               and sample["chaos_absent"] is (not fault), "unexpected targets or load source")
        start, stop = sample["before_ms"], sample["after_ms"]
        elapsed = sample["monotonic_ms"]
        bound = sample["clock_bound_ms"]
        node_time, local_time = sample["node_time_ms"], sample["local_time_ms"]
        _check(all(type(t) is int and t >= 0 for t in (start, stop, elapsed, bound, node_time, local_time))
               and start <= local_time <= stop and stop - start <= MAX_POLL_MS
               and max(abs(node_time - start), abs(node_time - local_time)) == bound <= CLOCK_BOUND_MS,
               "unbounded observation")
        if previous is not None:
            _check(previous["after_ms"] <= start and 0 < elapsed - previous["monotonic_ms"] <= SAMPLE_MS + MAX_POLL_MS
                   and stop - previous["before_ms"] <= SAMPLE_MS + MAX_POLL_MS, "observation gap")
        _check(abs((start - samples[0]["before_ms"]) - (elapsed - samples[0]["monotonic_ms"]))
               <= 5, "clock discontinuity")
        previous = sample
    return VerifiedSpan(samples[0]["after_ms"] + samples[0]["clock_bound_ms"],
                        samples[-1]["before_ms"] - samples[-1]["clock_bound_ms"], fault)


def score_control(plan, context, script, *, events, metrics, summary):
    return score_observed(plan, context, script, events=events, metrics=metrics, summary=summary, exposure=None)


def score_observed(plan, context, script, *, events, metrics, summary, exposure):
    """Use only the client stream for scoring. Keep state and monitoring separate."""
    try:
        span = _span(plan, context, script, fault=exposure is not None)
        if exposure is not None:
            _check(span == exposure, "exposure and generator observations disagree")
        problem = None
    except (ValueError, KeyError, TypeError, IndexError) as error:
        span = None
        problem = str(error)[:200]
    result = evaluate_capture(
        run_id=plan["run_id"], manifest_sha256=plan["manifest_sha256"],
        capture_id=context["generator"]["uid"], mode="fault" if exposure is not None else "control", span=span,
        events=events, metrics=metrics, summary=summary,
    )
    if problem:
        result["reason"] = problem
    return result
