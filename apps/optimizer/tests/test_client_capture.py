"""Reconcile raw k6 artifacts without a cluster or a running generator."""
from datetime import datetime, timezone
import json
import unittest

from fault_discovery.client_capture import VerifiedSpan, evaluate_capture


SETUP = 1_800_000_000_000
RUN = "74b561ab-e584-466f-a18e-c28cbbd21c30"
POD = "710293ad-3d91-4a98-a478-16f0f3ae5a82"
IDENTITY = dict(run_id=RUN, capture_id=POD)
DIGEST = "b" * 64
CONTROL = VerifiedSpan(SETUP, SETUP + 65_000, False)


def iso(ms):
    dt = datetime.fromtimestamp(ms // 1000, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{ms % 1000:03d}123456Z"


def stream(op, *, drops=(), shifts=None, outcomes=None, offset=0, boundary=False):
    """Build a full scenario with independently numbered iterations."""
    events, metrics = [], []
    origin = SETUP + offset
    counts = dict(planned=720, client_start=0, client_terminal=0, http_reqs=0,
                  iterations=0, boundary_calls=0, dropped_iterations=0)

    def point(metric, ms, **tags):
        counts[metric] += 1
        data = dict(tags=dict(**IDENTITY, scenario=op, **tags), value=1, time=iso(ms))
        metrics.append(json.dumps(dict(type="Point", metric=metric, data=data)))

    for slot in range(720 + int(boundary)):
        ms = origin + slot * 125 + (shifts or {}).get(slot, 0)
        if slot in drops:
            point("dropped_iterations", ms)
            continue
        vu = 1 + slot % 48 + (48 if op == "checkout" else 0)
        key = dict(**IDENTITY, operation=op, iteration=counts["iterations"], origin_ms=origin, vu_id=vu)
        if slot == 720:
            events.append(json.dumps(dict(**key, type="boundary", ms=ms)))
            point("boundary_calls", ms)
            point("iterations", ms)
            continue
        default = (200 if op == "browse" else 201, 0, False, 20)
        status, code, error, elapsed = (outcomes or {}).get(slot, default)
        events.append(json.dumps(dict(**key, type="start", setup_ms=SETUP, ms=ms)))
        events.append(json.dumps(dict(**key, type="terminal", start_ms=ms, ms=ms + elapsed,
                                     status=status, error_code=code, has_error=error,
                                     elapsed_ms=elapsed, http_duration_ms=elapsed)))
        point("client_start", ms)
        point("http_reqs", ms + elapsed, name=op, status=str(status),
              **({"error_code": str(code)} if code else {}))
        point("client_terminal", ms + elapsed)
        point("iterations", ms + elapsed)
    return events, metrics, counts


def change(raw, **fields):
    return json.dumps({**json.loads(raw), **fields})


class CaptureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.browse = stream("browse")
        cls.checkout = stream("checkout", offset=9, boundary=True)
        cls.setup = json.dumps(dict(**IDENTITY, type="setup", ms=SETUP, manifest_sha256=DIGEST))
        cls.end = json.dumps(dict(**IDENTITY, type="teardown", setup_ms=SETUP, ms=SETUP + 95_000))

    def capture(self, browse=None, checkout=None, **changes):
        b, c = browse or self.browse, checkout or self.checkout
        totals = dict(**IDENTITY, version=1, manifest_sha256=DIGEST, streams=dict(browse=b[2], checkout=c[2]))
        args = dict(**IDENTITY, manifest_sha256=DIGEST, mode="control", span=CONTROL,
                    events=[self.setup, *b[0], *c[0], self.end],
                    metrics=[*b[1], *c[1]], summary=json.dumps(totals))
        return evaluate_capture(**{**args, **changes})

    def assert_unknown(self, result, keep_checkout=True):
        self.assertIsNone(result["K"])
        self.assertIsNone(result["D"])
        self.assertFalse(result["control_client_pass"])
        self.assertIsNotNone(result["reason"])
        self.assertEqual(result["operations"]["browse"]["V"], 0)
        if keep_checkout:
            self.assertEqual(result["operations"]["checkout"]["K"], 0)

    def test_shared_window_independent_origins_and_iteration_zero(self):
        result = self.capture()
        self.assertEqual(result["window_ms"], [SETUP + 20_000, SETUP + 60_000])
        self.assertEqual(result["covered_until_ms"], SETUP + 65_000)
        self.assertEqual((result["K"], result["D"], result["control_client_pass"]), (0, -0.96, True))
        b, c = result["operations"].values()
        self.assertEqual((b["A"], c["A"], c["origin_ms"] - b["origin_ms"]), (320, 320, 9))
        self.assertEqual((c["counts"]["iterations"], c["counts"]["boundary_calls"]), (721, 1))

    def test_start_decides_membership_and_confirmed_failures_count_once(self):
        outcomes = {159: (500, 1500, False, 400), 160: (500, 1500, False, 50),
                    161: (0, 1050, True, 5000), 162: (0, 1212, True, 12),
                    163: (200, 0, False, 5000), 479: (200, 0, False, 5001),
                    480: (0, 1050, True, 5000)}
        result = self.capture(stream("browse", outcomes=outcomes))
        row = result["operations"]["browse"]
        self.assertEqual(row["failures_by_cause"], dict(http=1, timeout=1, transport=1, deadline=1))
        self.assertEqual((row["A"], row["F"], row["G"], row["H"]), (320, 4, 316, 1))
        self.assertEqual((result["K"], result["D"]), (1, 0.25))

    def test_expected_status_depends_on_route(self):
        checkout = stream("checkout", outcomes={i: (200, 0, False, 20) for i in range(160, 164)})
        result = self.capture(checkout=checkout)
        self.assertEqual(result["breached_operations"], ["checkout"])
        self.assertEqual(result["D"], 0.25)

    def test_drop_accounting_at_delivery_threshold_and_empty_window(self):
        for count in (16, 17, 320):
            with self.subTest(count=count):
                result = self.capture(stream("browse", drops=range(160, 160 + count), boundary=True))
                row = result["operations"]["browse"]
                self.assertEqual((row["A"], row["drops_in_window"], row["Z"]), (320-count, count, int(count > 16)))
                self.assertEqual(result["control_client_pass"], count == 16)
                self.assertEqual(result["K"], None if count == 320 else 0)

    def test_shifts_across_both_edges_and_half_slot_rule(self):
        for shifts, expected in (({160: -1}, (319, 0, 1)), ({480: -62}, (321, 1, 0)),
                                 ({160: -4, 480: -1}, (320, 1, 1))):
            row = self.capture(stream("browse", shifts=shifts))["operations"]["browse"]
            self.assertEqual((row["A"], row["moved_in"], row["moved_out"]), expected)
        for shift in (-63, 63):
            self.assert_unknown(self.capture(stream("browse", shifts={50: shift})))

    def test_missing_slot_even_when_all_totals_agree(self):
        events, metrics, totals = stream("browse", drops={220})
        reduced = [line for line in metrics if "dropped_iterations" not in line]
        self.assert_unknown(self.capture((events, reduced, {**totals, "dropped_iterations": 0})))

    def test_missing_or_duplicate_terminal_outside_window(self):
        events, metrics, totals = self.browse
        for bad in (events[:1] + events[2:], events + [events[1]]):
            self.assert_unknown(self.capture((bad, metrics, totals)))

    def test_conflicting_terminal_and_unknown_errors(self):
        events, metrics, totals = self.browse
        for changes in (dict(vu_id=4), dict(start_ms=SETUP+1), dict(origin_ms=SETUP+1),
                        dict(elapsed_ms=21), dict(status=0, error_code=1000, has_error=True),
                        dict(status=0, error_code=1050, has_error=False), dict(error_code=1500),
                        dict(status=True), dict(http_duration_ms=80)):
            damaged = [events[0], change(events[1], **changes), *events[2:]]
            self.assert_unknown(self.capture((damaged, metrics, totals)))

    def test_reject_vu_overlap_and_session_conflicts(self):
        events, metrics, totals = stream("browse", outcomes={0: (200, 0, False, 200)})
        damaged = [change(line, vu_id=1) if i in (2, 3) else line for i, line in enumerate(events)]
        result = self.capture((damaged, metrics, totals))
        self.assert_unknown(result)
        self.assertIn("overlapping", result["operations"]["browse"]["reason"])
        for key in ("run_id", "capture_id"):
            self.assert_unknown(self.capture(([change(events[0], **{key: POD if key == "run_id" else RUN}),
                                               *events[1:]], metrics, totals)), False)
        self.assert_unknown(self.capture(([change(events[0], vu_id=49), *events[1:]], metrics, totals)), False)

    def test_unclassified_generator_error_with_consistent_counters(self):
        for code in (1000, 1020):
            bad = stream("checkout", outcomes={205: (0, code, True, 5000)})
            result = self.capture(checkout=bad)
            self.assertIsNone(result["D"])
            self.assertIsNone(result["operations"]["checkout"]["F"])
            self.assertEqual(result["operations"]["browse"]["K"], 0)

    def test_matching_totals_do_not_prove_matching_http_samples(self):
        events, metrics, totals = stream("browse", outcomes={10: (500, 1500, False, 12)})
        changed = list(metrics)
        # Exchange HTTP sample timestamps while preserving status counts.
        for slot, other in ((10, 11), (11, 10)):
            point = json.loads(metrics[4 * slot + 1])
            point["data"]["time"] = iso(SETUP + other * 125 + 10)
            changed[4 * slot + 1] = json.dumps(point)
        result = self.capture((events, changed, totals))
        self.assert_unknown(result)
        self.assertIn("no matching HTTP", result["operations"]["browse"]["reason"])

    def test_counters_headers_and_summary_must_agree(self):
        events, metrics, totals = self.browse
        self.assert_unknown(self.capture((events, metrics[:-1], totals)))
        self.assert_unknown(self.capture((events, metrics, {**totals, "planned": 719})))
        for i, field, value in ((0, "value", True), (1, "time", iso(SETUP+100)), (1, "time", "invalid")):
            point = json.loads(metrics[i])
            point["data"][field] = value
            self.assert_unknown(self.capture((events, [*metrics[:i], json.dumps(point), *metrics[i+1:]], totals)))
        self.assert_unknown(self.capture((events, [metrics[0].replace(POD, RUN), *metrics[1:]], totals)), False)

    def test_global_markers_and_strict_json(self):
        for events in ([self.setup, self.setup, self.end], [self.end], [self.setup], [self.setup, self.end, self.end],
                       [change(self.setup, manifest_sha256="a"*64), self.end], [self.setup, change(self.end, setup_ms=0)]):
            result = self.capture(events=events)
            self.assert_unknown(result, False)
            self.assertNotEqual(result["reason"], "unscored operation")
        for bad in ('{"version":1,"version":1}', '{"x":NaN}', '{"v":1e999}', '{'):
            self.assert_unknown(self.capture(summary=bad), False)
        self.assert_unknown(self.capture(run_id="invalid"), False)

    def test_joint_fault_anchor_and_required_coverage(self):
        span = VerifiedSpan(SETUP+18_000, SETUP+68_000, True)
        result = self.capture(mode="fault", span=span)
        self.assertEqual(result["window_ms"], [SETUP+23_000, SETUP+63_000])
        self.assertEqual(result["K"], 0)
        for span in (None, CONTROL, VerifiedSpan(SETUP-1, SETUP+80_000, True),
                     VerifiedSpan(SETUP+18_000, SETUP+67_999, True)):
            self.assert_unknown(self.capture(mode="fault", span=span), False)
        late = VerifiedSpan(SETUP+40_001, SETUP+90_001, True)
        self.assert_unknown(self.capture(mode="fault", span=late))


if __name__ == "__main__":
    unittest.main()
