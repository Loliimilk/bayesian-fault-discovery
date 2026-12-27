"""Reconcile two k6 streams against a common, independently verified span."""

from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
import json
import math
import re
from uuid import UUID

from .client_score import DEADLINE_MS, NOMINAL_STARTS, Window, score_trial


EXPECTED = {"browse": 200, "checkout": 201}
STEP_MS = 125
DURATION_MS = 90_000
SLOTS = DURATION_MS // STEP_MS
VUS = 48
COUNTERS = ("client_start", "client_terminal", "http_reqs", "iterations", "boundary_calls", "dropped_iterations")
TRANSPORT = {1010, 1050, 1100, 1101, 1200, 1201, 1210, 1211, 1212, 1220}


@dataclass(frozen=True)
class VerifiedSpan:
    """Continuous controller coverage. A fault starts at the first joint confirmation."""

    first_ms: int
    through_ms: int
    fault: bool


def _require(ok, reason):
    if not ok:
        raise ValueError(reason)


def _uint(n):
    _require(type(n) is int and n >= 0, "expected nonnegative integer")
    return n


def _unique(items):
    obj = dict(items)
    _require(len(obj) == len(items), "duplicate JSON key")
    return obj


def _finite(value):
    number = float(value)
    _require(math.isfinite(number), "nonfinite JSON value")
    return number


def _decode(line):
    row = json.loads(line, object_pairs_hook=_unique, parse_constant=_finite, parse_float=_finite)
    _require(isinstance(row, dict), "expected JSON object")
    return row


def _timestamp(value):
    # k6 writes RFC 3339 with up to nine fractional digits. Truncate to the
    # same integer milliseconds used by Date.now(), including on Python 3.10.
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})", value)
    _require(match, "invalid k6 timestamp")
    base, fraction, zone = match.groups()
    stamp = datetime.fromisoformat(base + ("+00:00" if zone == "Z" else zone))
    return int(stamp.timestamp()) * 1000 + int(((fraction or "") + "000")[:3])


def _read(events, metrics, summary, identity, digest):
    def identify(row):
        _require(isinstance(row, dict) and identity.items() <= row.items(), "foreign run or capture")

    totals = _decode(summary)
    identify(totals)
    _require(_uint(totals["version"]) == 1 and totals["manifest_sha256"] == digest
             and isinstance(totals["streams"], dict) and totals["streams"].keys() == EXPECTED.keys(),
             "wrong summary or manifest")
    rows = {op: [] for op in EXPECTED}
    points = {op: defaultdict(list) for op in EXPECTED}
    setup = end = None
    for line in events:
        event = _decode(line)
        identify(event)
        kind, ms = event["type"], _uint(event["ms"])
        _require(end is None, "event after teardown")
        if kind == "setup":
            _require(setup is None and event["manifest_sha256"] == digest, "invalid setup")
            setup = ms
        elif kind == "teardown":
            _require(setup is not None and _uint(event["setup_ms"]) == setup, "invalid teardown")
            end = ms
        else:
            _require(setup is not None and kind in ("start", "terminal", "boundary"), "unexpected event")
            rows[event["operation"]].append(event)
    _require(setup is not None and end is not None and end > setup, "missing or reversed markers")

    for line in metrics:
        sample = _decode(line)
        _require(sample["type"] in ("Point", "Metric"), "unexpected metric record")
        metric = sample["metric"]
        if sample["type"] != "Point" or metric not in COUNTERS:
            continue
        data = sample["data"]
        tags = data["tags"]
        identify(tags)
        points[tags["scenario"]][metric].append(data)
    return setup, end, rows, points, totals["streams"]


def _window(setup, end, span, mode):
    _require(isinstance(span, VerifiedSpan) and mode in ("control", "fault")
             and span.fault is (mode == "fault"), "missing or incompatible verified span")
    first = _uint(span.first_ms)
    anchor = first if span.fault else setup + 15_000
    left, right = anchor + 5_000, anchor + 45_000
    _require(setup <= anchor and first <= left and min(_uint(span.through_ms), end) >= right + DEADLINE_MS,
             "incomplete observation or deadline coverage")
    return anchor, left, right


def _cause(event, expected):
    status, code, error = _uint(event["status"]), _uint(event["error_code"]), event["has_error"]
    _require(type(error) is bool, "invalid error flag")
    if code in TRANSPORT:
        _require(error and (status == 0 or 100 <= status <= 599), "contradictory transport outcome")
        return "timeout" if code in (1050, 1211) else "transport"
    _require(100 <= status <= 599 and (code == 0 or status >= 400 and code == 1000 + status)
             and (not error or status >= 400), "unknown or contradictory HTTP outcome")
    if status != expected:
        return "http"
    return "deadline" if event["elapsed_ms"] > DEADLINE_MS else None


def _counters(op, points, summary, origin, end):
    times = {}
    for key in COUNTERS:
        stamps = []
        for point in points[key]:
            stamp = _timestamp(point["time"])
            _require(_uint(point["value"]) == 1 and origin <= stamp <= end, "invalid counter point")
            stamps.append(stamp)
        times[key] = sorted(stamps)
    counts = {key: len(times[key]) for key in COUNTERS}
    _require(isinstance(summary, dict) and all(type(n) is int for n in summary.values())
             and summary == {"planned": SLOTS, **counts}, "counter and summary mismatch")
    http = defaultdict(list)
    for point in points["http_reqs"]:
        tags = point["tags"]
        _require(tags["name"] == op, "wrong HTTP route")
        http[tags["status"], tags.get("error_code", "0")].append(_timestamp(point["time"]))
    for stamps in http.values():
        stamps.sort()
    return times, http


def _schedule(origin, left, right, starts, drops):
    observed = sorted([*starts, *drops])
    _require(len(observed) == SLOTS, "incomplete or excess scheduled slots")
    moved_in = moved_out = 0
    offsets = []
    for i, stamp in enumerate(observed):
        due = origin + i * STEP_MS
        offsets.append(stamp - due)
        planned, actual = left <= due < right, left <= stamp < right
        moved_in += int(actual and not planned)
        moved_out += int(planned and not actual)
    worst = max(map(abs, offsets))
    _require(2 * worst < STEP_MS, f"ambiguous slot assignment (max offset {worst} ms)")
    dropped = sum(left <= t < right for t in drops)
    count = sum(left <= t < right for t in starts)
    _require(count + dropped == NOMINAL_STARTS + moved_in - moved_out, "unexplained delivery gap")
    return {"slot_offset_ms": [min(offsets), max(offsets)], "moved_in": moved_in, "moved_out": moved_out,
            "drops_in_window": dropped, "starts_in_window": count}


def _measure(op, events, points, summary, setup, end, left, right):
    _require(events, "missing stream")
    origin = _uint(events[0]["origin_ms"])
    limit = origin + DURATION_MS
    _require(setup <= origin <= left and right + DEADLINE_MS <= limit <= end, "incomplete load coverage")
    starts, stops, boundary = {}, {}, {}
    tables = {"start": starts, "terminal": stops, "boundary": boundary}
    for event in events:
        table = tables[event["type"]]
        index, vu = _uint(event["iteration"]), _uint(event["vu_id"])
        _require(index not in table and index <= SLOTS, "duplicate or invalid iteration")
        _require(1 <= vu <= 2 * VUS and _uint(event["origin_ms"]) == origin
                 and origin <= event["ms"] <= end, "invalid VU, origin or time")
        table[index] = event
    n = len(starts)
    _require(starts.keys() == stops.keys() == set(range(n)), "unpaired or missing iteration")
    _require(not boundary or (set(boundary) == {n} and 2 * abs(boundary[n]["ms"] - limit) < STEP_MS
                             and (n == SLOTS or boundary[n]["ms"] >= limit)), "invalid boundary callback")
    times, http = _counters(op, points, summary, origin, end)
    _require(len(times["http_reqs"]) == n and len(times["iterations"]) == n + len(boundary),
             "request or iteration count mismatch")
    for metric, table in (("client_start", starts), ("client_terminal", stops), ("boundary_calls", boundary)):
        stamps = sorted(e["ms"] for e in table.values())
        _require(len(stamps) == len(times[metric]) and all(
            0 <= t - s < STEP_MS for s, t in zip(stamps, times[metric])), "counter and event mismatch")

    schedule = _schedule(origin, left, right, [s["ms"] for s in starts.values()], times["dropped_iterations"])
    causes, requests = Counter(), []
    success, busy = [], defaultdict(list)
    for i, start in starts.items():
        stop = stops[i]
        s, t, vu = start["ms"], stop["ms"], start["vu_id"]
        _require(_uint(start["setup_ms"]) == setup and _uint(stop["start_ms"]) == s
                 and stop["vu_id"] == vu and s < limit and t - s == _uint(stop["elapsed_ms"]),
                 "conflicting start and terminal")
        duration = stop["http_duration_ms"]
        _require(type(duration) in (float, int) and 0 <= duration <= t - s + 1,
                 "invalid HTTP duration")
        busy[vu].append((s, t))
        cause = _cause(stop, EXPECTED[op])
        requests.append((t, s, str(stop["status"]), str(stop["error_code"])))
        if left <= s < right:
            if cause:
                causes[cause] += 1
            else:
                success.append(t - s)

    # HTTP samples lack iteration IDs. Match by status and code, assigning
    # the earliest available sample to the request that finished first.
    for t, s, status, code in sorted(requests):
        stamps = http[status, code]
        pos = bisect_left(stamps, s)
        _require(pos < len(stamps) and stamps[pos] <= t, "no matching HTTP sample")
        stamps.pop(pos)
    _require(len(busy) <= VUS, "too many VUs in stream")
    for intervals in busy.values():
        intervals.sort()
        _require(all(a[1] <= b[0] for a, b in zip(intervals, intervals[1:])), "overlapping requests on one VU")
    finished = sorted(e["ms"] for e in [*stops.values(), *boundary.values()])
    _require(all(t <= point for t, point in zip(finished, times["iterations"])), "premature iteration completion")
    details = {**schedule, "origin_ms": origin, "failures_by_cause": dict(causes), "counts": summary}
    return Window(schedule["starts_in_window"], sum(causes.values()), tuple(success), None), details


def evaluate_capture(*, run_id: str, capture_id: str, manifest_sha256: str, mode: str,
                     span: VerifiedSpan | None, events: Iterable[str], metrics: Iterable[str], summary: str) -> dict:
    """Consume raw JSONL streams and a JSON summary. Do not infer missing evidence."""
    identity = {"run_id": run_id, "capture_id": capture_id}
    result = {**identity, "mode": mode, "manifest_sha256": manifest_sha256}
    windows, diagnostics = {}, {}
    invalid = (ValueError, KeyError, TypeError, AttributeError, OverflowError, OSError, RecursionError)
    try:
        _require(all(isinstance(uid, str) and str(UUID(uid)) == uid and UUID(uid).version == 4
                     for uid in identity.values()), "invalid run or capture UUID")
        _require(re.fullmatch("[0-9a-f]{64}", manifest_sha256), "invalid manifest digest")
        setup, end, rows, points, totals = _read(events, metrics, summary, identity, manifest_sha256)
        anchor, left, right = _window(setup, end, span, mode)
        result.update(setup_ms=setup, teardown_ms=end, anchor_ms=anchor, window_ms=[left, right],
                      covered_until_ms=right + DEADLINE_MS)
        vus = [{_uint(e["vu_id"]) for e in rows[op]} for op in EXPECTED]
        _require(vus[0].isdisjoint(vus[1]), "shared VU across concurrent streams")
    except invalid as error:
        return {**result, **score_trial(browse=None, checkout=None), "reason": str(error)[:200]}

    for op in EXPECTED:
        try:
            windows[op], diagnostics[op] = _measure(op, rows[op], points[op], totals[op], setup, end, left, right)
        except invalid as error:
            windows[op] = None
            diagnostics[op] = {"reason": str(error)[:200]}
    scores = score_trial(**windows)
    for op, detail in diagnostics.items():
        scores["operations"][op].update(detail)
    return {**result, **scores, "reason": "unscored operation" if scores["D"] is None else None}
