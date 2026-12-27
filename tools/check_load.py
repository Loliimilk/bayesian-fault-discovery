"""Cross-check k6 stream accounting for a control. This is not a trial score."""
import argparse
from collections import Counter
import json
from pathlib import Path


COUNTERS = ("client_start", "client_terminal", "http_reqs", "iterations", "boundary_calls", "dropped_iterations")


def check(ok, message):
    if not ok:
        raise ValueError(message)


def inspect(plan, summary, events, metrics):
    identity = {"run_id": plan["run_id"], "capture_id": summary["capture_id"]}
    check(summary["run_id"] == plan["run_id"] and summary["manifest_sha256"] == plan["manifest_sha256"]
          and summary["version"] == 1 and plan["delays_ms"] == [0] * 11, "Unexpected control summary")
    streams = {s["id"]: s for s in plan["streams"]}
    check(set(streams) == set(summary["streams"]) == {"browse", "checkout"}, "Unexpected streams")
    counts = {op: Counter() for op in streams}
    for point in metrics:
        if point["type"] != "Point" or point["metric"] not in COUNTERS:
            continue
        data = point["data"]
        tags = data["tags"]
        check(identity.items() <= tags.items() and tags["scenario"] in streams, "Unexpected metric origin")
        check(type(data["value"]) is int and data["value"] > 0, "Invalid counter increment")
        counts[tags["scenario"]][point["metric"]] += data["value"]

    events = list(events)
    check(len(events) >= 2 and events[0]["type"] == "setup" and events[-1]["type"] == "teardown",
          "Missing setup or teardown")
    setup, end = events[0]["ms"], events[-1]["ms"]
    check(events[0]["manifest_sha256"] == plan["manifest_sha256"] and events[-1]["setup_ms"] == setup,
          "Inconsistent setup")
    for event in events:
        check(identity.items() <= event.items() and setup <= event["ms"] <= end, "Unexpected event origin or time")
    rows = {op: {"start": {}, "terminal": {}, "boundary": {}} for op in streams}
    for event in events[1:-1]:
        bucket = rows[event["operation"]][event["type"]]
        index = event["iteration"]
        check(type(index) is int and index >= 0 and index not in bucket, "Invalid or duplicate iteration")
        bucket[index] = event

    report = {}
    for op, stream in streams.items():
        starts, stops, extra = (rows[op][key] for key in ("start", "terminal", "boundary"))
        n = stream["starts_per_second"] * stream["duration_s"]
        check(starts.keys() == stops.keys() and starts.keys().isdisjoint(extra), "Unpaired request")
        origins = {e["origin_ms"] for e in [*starts.values(), *extra.values()]}
        check(len(origins) == 1, "Missing or inconsistent scenario origin")
        origin = origins.pop()
        limit = origin + 1000 * stream["duration_s"]
        check(setup <= origin and end >= limit, "Incomplete schedule")
        for i, start in starts.items():
            stop = stops[i]
            check(i < n and origin <= start["ms"] < limit and start["setup_ms"] == setup, "Out-of-range start")
            check(start["ms"] == stop["start_ms"] and start["vu_id"] == stop["vu_id"]
                  and stop["origin_ms"] == origin and stop["ms"] - start["ms"] == stop["elapsed_ms"] >= 0,
                  "Inconsistent terminal")
        check(all(i >= n or e["ms"] >= limit for i, e in extra.items()), "Unexpected suppressed request")
        totals = {key: counts[op][key] for key in COUNTERS}
        check(summary["streams"][op] == {"planned": n, **totals}, "Summary differs from raw counters")
        check(totals["client_start"] == totals["client_terminal"] == totals["http_reqs"] == len(starts)
              and totals["boundary_calls"] == len(extra) and totals["iterations"] == len(starts) + len(extra),
              "Counters differ from events")
        offsets = [e["ms"] - setup for e in starts.values()]
        report[op] = {**totals, "before_window": sum(t < 20000 for t in offsets),
                      "in_window": sum(20000 <= t < 60000 for t in offsets),
                      "after_window": sum(t >= 60000 for t in offsets),
                      "drained": sum(e["ms"] >= limit for e in stops.values()),
                      "complete": len(starts) == n and totals["dropped_iterations"] == 0}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("summary", type=Path)
    args = parser.parse_args()
    try:
        summary = json.loads(args.summary.read_bytes())
        uid = summary["capture_id"]
        check(args.summary.name == uid + ".summary.json", "Unexpected summary filename")
        with args.summary.with_name(uid + ".events.jsonl").open(encoding="utf-8") as events, \
                args.summary.with_name(uid + ".metrics.jsonl").open(encoding="utf-8") as metrics:
            report = inspect(json.loads(args.manifest.read_bytes()), summary, map(json.loads, events),
                             map(json.loads, metrics))
        print(json.dumps(report, indent=2))
        return 0 if all(row["complete"] for row in report.values()) else 1
    except (OSError, KeyError, TypeError, ValueError) as error:
        print("Cannot confirm stream counts.", error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
