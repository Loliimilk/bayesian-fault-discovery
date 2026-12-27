"""Boundary checks and independent references for the two client streams."""

from fractions import Fraction
import json
from math import ceil
import unittest

from fault_discovery.client_score import Window, score_operation, score_trial


def healthy(starts=320):
    return Window(starts, 0, (240,) * starts, None)


class OperationTests(unittest.TestCase):
    def test_exact_error_limit_and_latency_target(self):
        row = score_operation(Window(100, 1, (500,) * 99, None))
        self.assertEqual((row["E"], row["J"], row["H"], row["L_ms"]), (0.01, 0, 0, 500))
        self.assertEqual((row["K"], row["D_op"]), (0, 0))
        self.assertFalse(row["error_breach"])
        self.assertFalse(row["latency_breach"])

    def test_exact_slow_limit_and_deadline(self):
        row = score_operation(Window(100, 0, (5000,) + (450,) * 99, None))
        self.assertEqual((row["H"], row["J"], row["L_ms"]), (1, 0.01, 450))
        self.assertEqual((row["K"], row["D_op"]), (0, -0.1))
        row = score_operation(Window(99, 0, (450,) * 98 + (5000,), None))
        self.assertEqual((row["K"], row["D_op"]), (1, 9))

    def test_one_slow_success_among_99_is_over_budget(self):
        row = score_operation(Window(100, 1, (501,) + (1,) * 98, None))
        self.assertEqual((row["A"], row["F"], row["G"], row["H"]), (100, 1, 99, 1))
        self.assertEqual((row["E"], row["J"]), (1 / 100, 1 / 99))
        self.assertFalse(row["error_breach"])
        self.assertTrue(row["latency_breach"])
        self.assertEqual((row["K"], row["D_op"]), (1, 1 / 500))

    def test_all_failed_has_no_success_percentile(self):
        row = score_operation(Window(320, 320, (), None))
        self.assertEqual((row["G"], row["H"], row["E"], row["K"], row["D_op"]), (0, 0, 1, 1, 99))
        for key in ("L_ms", "J", "latency_breach"):
            self.assertIsNone(row[key])

    def test_no_starts_is_distinct_from_missing_evidence(self):
        empty = score_operation(healthy(0))
        missing = score_operation(None)
        self.assertEqual((empty["V"], empty["A"], empty["Z"], empty["reason"]), (1, 0, 1, "empty_window"))
        self.assertEqual((missing["V"], missing["A"], missing["Z"]), (0, None, None))
        for row in (empty, missing):
            for key in ("E", "J", "L_ms", "K", "D_op", "error_breach", "latency_breach"):
                self.assertIsNone(row[key])

    def test_unknown_or_contradictory_outcomes_are_not_failures(self):
        for starts, reason in ((320, "unresolved_outcome"), (318, "excess_outcomes")):
            row = score_operation(Window(starts, 2, (120,) * 317, None))
            self.assertEqual((row["V"], row["F"], row["G"], row["reason"]), (0, 2, 317, reason))
            for key in ("K", "D_op", "E", "J", "L_ms"):
                self.assertIsNone(row[key])

    def test_reject_invalid_summary_types_and_out_of_range_times(self):
        for value in (True, -1, 1.0, float("nan"), float("inf"), None, "1"):
            for window in (Window(value, 0, (), None), Window(0, value, (), None), Window(1, 0, (value,), None)):
                with self.subTest(window=window), self.assertRaises(ValueError):
                    score_operation(window)
        for window in (Window(1, 0, (5001,), None), Window(1, 0, b"1", None),
                       Window(1, 0, (10,), " "), Window(1, 0, (10,), False)):
            with self.assertRaises(ValueError):
                score_operation(window)

    def test_rational_reference_around_both_limits(self):
        for starts in range(1, 322):
            for failed in {0, starts // 100, starts // 100 + 1}:
                good = starts - failed
                for slow in {good // 100, min(good, good // 100 + 1)}:
                    times = (501,) * slow + (42,) * (good - slow)
                    row = score_operation(Window(starts, failed, times, None))
                    error = Fraction(failed, starts)
                    breach = error > Fraction(1, 100)
                    severity = 100 * error
                    if good:
                        breach = breach or Fraction(slow, good) > Fraction(1, 100)
                        rank = ceil(Fraction(99 * good, 100))
                        latency = 501 if rank > good - slow else 42
                        self.assertEqual(row["L_ms"], latency)
                        severity = max(severity, Fraction(latency, 500))
                    self.assertEqual(row["K"], int(breach))
                    self.assertEqual(row["D_op"], float(severity - 1))
                    self.assertEqual(row["D_op"] > 0, breach)


class TrialTests(unittest.TestCase):
    def test_pooling_would_hide_checkout_breach(self):
        trial = score_trial(browse=healthy(), checkout=Window(320, 4, (420,) * 316, None))
        self.assertLess(4 / 640, 0.01)
        self.assertEqual(trial["operations"]["browse"]["D_op"], -0.52)
        self.assertEqual(trial["operations"]["checkout"]["E"], 0.0125)
        self.assertEqual(trial["breached_operations"], ["checkout"])
        self.assertEqual((trial["K"], trial["D"], trial["control_client_pass"]), (1, 0.25, False))

    def test_worst_operation_can_be_either_route(self):
        latency = Window(320, 0, (1000,) * 4 + (50,) * 316, None)
        errors = Window(320, 4, (50,) * 316, None)
        for first, second in ((latency, errors), (errors, latency)):
            trial = score_trial(browse=first, checkout=second)
            self.assertEqual(trial["breached_operations"], ["browse", "checkout"])
            self.assertEqual((trial["K"], trial["D"]), (1, 1))

    def test_accounted_shortfall_is_not_a_breach(self):
        for n in (303, 304, 320, 321):
            trial = score_trial(browse=healthy(n), checkout=healthy())
            row = trial["operations"]["browse"]
            self.assertEqual((row["Z"], row["P"]), (int(n < 304), max(0, 320 - n) / 320))
            self.assertEqual((trial["K"], trial["D"]), (0, -0.52))
            self.assertEqual(trial["control_client_pass"], n >= 304)
        trial = score_trial(browse=healthy(), checkout=Window(300, 4, (100,) * 296, None))
        self.assertEqual((trial["K"], trial["D"]), (1, 1 / 3))

    def test_missing_peer_withholds_trial_even_after_a_confirmed_breach(self):
        for peer in (None, healthy(0), Window(320, 0, (10,) * 319, None),
                     Window(303, 0, (10,) * 303, "unexplained_gap")):
            trial = score_trial(browse=Window(320, 320, (), None), checkout=peer)
            self.assertEqual(trial["breached_operations"], ["browse"])
            self.assertEqual(trial["operations"]["browse"]["D_op"], 99)
            self.assertIsNotNone(trial["operations"]["checkout"]["reason"])
            self.assertEqual((trial["K"], trial["D"], trial["control_client_pass"]), (None, None, False))
            self.assertEqual(json.loads(json.dumps(trial, allow_nan=False)), trial)


if __name__ == "__main__":
    unittest.main()
