"""Acquisition policy on controlled posteriors and the actual target registry."""
from dataclasses import replace
import math
import unittest

from fault_discovery.acquisition import rank_candidates
from fault_discovery.fault_space import DelayCommand, DelaySpace
from fault_discovery.gaussian_process import GPParameters, Observation, Prediction, predict
from test_gp_reference import store_space


SPACE = store_space()


def command(*doses, space=SPACE):
    return DelayCommand(space, doses + (0,) * (len(space.target_order) - len(doses)))


def forecast(c, z=0.0, *, latent=0.25, noise=0.01):
    future = latent + noise
    p = math.erfc(-z / math.sqrt(2)) / 2
    return Prediction(c, z * math.sqrt(future), latent, future, z, p)


def order(result):
    return [entry.prediction.command for entry in result.ordered]


class AcquisitionTests(unittest.TestCase):
    def setUp(self):
        self.healthy = Observation(command(0, 0, 50), -0.75)
        self.expensive = Observation(command(1500, 1500), 0.1)
        self.boundary = Observation(command(1500), 1.0)

    def test_strict_breach_and_no_cap_before_first_hit(self):
        candidates = [forecast(command(50), 2), forecast(command(800, 800), 3)]
        result = rank_candidates([self.healthy, Observation(command(1500), 0)], candidates)
        self.assertEqual(result.phase, "first")
        self.assertIsNone(result.best_cost)
        self.assertEqual(order(result), [command(800, 800), command(50)])

    def test_probability_tails_keep_their_order(self):
        for low, high in ((-1000, -900), (40, 41)):
            pair = [forecast(command(50), low), forecast(command(150), high)]
            self.assertEqual(pair[0].probability, pair[1].probability)
            result = rank_candidates([self.healthy], pair)
            self.assertEqual(result.winner.prediction, pair[1])
            self.assertEqual(result.ties, 1)

    def test_expensive_breach_prioritizes_inclusive_cap_over_gain(self):
        candidates = [forecast(command(800, 800), 9), forecast(command(400, 800), -1),
                      forecast(command(1500), 0), forecast(command(50), -0.1)]
        result = rank_candidates([self.healthy, self.expensive], candidates)
        self.assertEqual(result.phase, "cap")
        self.assertEqual(result.best_cost, self.expensive.command.cost)
        self.assertEqual(order(result), [command(1500), command(50), command(400, 800)])

    def test_cap_uses_registry_size(self):
        small = DelaySpace("pair", ("a", "b"))
        a, b = command(800, 800, space=small), command(1500, 1500, space=small)
        self.assertFalse(a.within_cap)
        self.assertTrue(command(800, 400).within_cap)
        self.assertFalse(command(800, 400, space=small).within_cap)
        rows = [Observation(b, 1)]
        result = rank_candidates(rows, [forecast(a, 2), forecast(command(1500, space=small))])
        self.assertEqual(result.phase, "cap")
        self.assertEqual(order(result), [command(1500, space=small)])

    def test_no_bounded_candidate_falls_back_to_positive_improvement(self):
        a, b = command(800, 800), command(800, 1500)
        result = rank_candidates([self.expensive], [forecast(a), forecast(b)])
        self.assertEqual(result.phase, "improve")
        self.assertEqual(order(result), [a, b])

    def test_best_breach_on_cap_excludes_equal_cost_and_higher_cost(self):
        rows = [self.expensive, self.boundary, self.healthy]
        result = rank_candidates(rows, [forecast(command(0, 1500), 5), forecast(command(150), -1),
                                        forecast(command(800, 800), 3)])
        self.assertEqual(result.phase, "improve")
        self.assertEqual(result.best_cost, SPACE.cost_cap)
        self.assertEqual(order(result), [command(150)])

    def test_improvement_balances_gain_and_probability(self):
        candidates = [forecast(command(800), 1), forecast(command(50)), forecast(command(150), -2)]
        result = rank_candidates([self.boundary], candidates)
        self.assertEqual(order(result), [command(50), command(800), command(150)])
        for entry in result.ordered:
            f = entry.prediction
            gain = result.best_cost - f.command.cost
            self.assertAlmostEqual(math.exp(entry.score), gain * f.probability, places=14)

    def test_improvement_remains_finite_after_probability_underflow(self):
        pair = [forecast(command(50), -41), forecast(command(150), -40)]
        self.assertTrue(all(f.probability == 0 for f in pair))
        result = rank_candidates([self.boundary], pair)
        self.assertEqual(result.winner.prediction, pair[1])
        self.assertTrue(all(math.isfinite(entry.score) for entry in result.ordered))

    def test_coverage_prefers_latent_uncertainty_to_measurement_noise(self):
        best = Observation(command(50), 0.01)
        noisy = forecast(command(0, 50), 2, latent=0.1, noise=10)
        uncertain = forecast(command(1500), -2, latent=0.8)
        result = rank_candidates([best, self.healthy], [noisy, uncertain])
        self.assertEqual(result.phase, "coverage")
        self.assertEqual(result.winner.prediction, uncertain)
        self.assertEqual(result.winner.score, 0.8)
        self.assertEqual(len(result.ordered), 2)

    def test_coverage_after_exhausting_all_cheaper_expensive_commands(self):
        rows = [Observation(command(800, 800), 0.2)]
        result = rank_candidates(rows, [forecast(command(1500, 1500))])
        self.assertEqual(result.phase, "coverage")

    def test_ties_use_preassigned_order_without_changing_raw_scores(self):
        a, b = forecast(command(400), 1), forecast(command(50), 1 + 1e-13)
        c = forecast(command(800), 1 - 1e-11)
        for pair in ([a, b], [b, a]):
            result = rank_candidates([self.healthy], [c, *pair])
            self.assertEqual(result.ties, 2)
            self.assertEqual(result.winner.prediction, pair[0])
            self.assertEqual(result.winner.score, pair[0].z)
            self.assertEqual(result.winner.sort_key, 1)

    def test_real_model_on_zero_responses_keeps_entire_tie_order(self):
        grid = list(SPACE.commands())
        rows = [Observation(c, 0) for c in grid[:2]]
        pool = grid[:1:-1]
        forecasts = predict(rows, pool, GPParameters(SPACE))
        result = rank_candidates(rows, forecasts)
        self.assertEqual(result.phase, "first")
        self.assertEqual(result.ties, 1428)
        self.assertEqual(order(result), pool)

    def test_restricting_support_preserves_global_cost_and_cap_membership(self):
        rows = [self.expensive, Observation(command(1500, 800), -0.1)]
        params = GPParameters(SPACE)
        full = [c for c in SPACE.commands() if c not in {row.command for row in rows}]
        subset = list(SPACE.commands(("order", "catalog", "inventory", "pricing")))
        wide = rank_candidates(rows, predict(rows, full, params))
        narrow = rank_candidates(rows, predict(rows, subset, params))
        self.assertEqual((wide.phase, narrow.phase), ("cap", "cap"))
        self.assertEqual(wide.best_cost, narrow.best_cost)
        self.assertEqual((len(wide.ordered), len(narrow.ordered)), (880, 110))
        self.assertEqual(set(order(narrow)), set(order(wide)).intersection(subset))

    def test_rejects_empty_or_unordered_inputs(self):
        f = forecast(command(50))
        for rows, forecasts in (([], [f]), ([None], [f]), ([self.healthy], []),
                                ([self.healthy], {f}), ([self.healthy], [None])):
            with self.assertRaises(ValueError):
                rank_candidates(rows, forecasts)

    def test_rejects_repeated_observed_and_control_commands(self):
        f = forecast(command(50))
        for forecasts in ([f, f], [forecast(self.healthy.command)], [forecast(SPACE.control)]):
            with self.assertRaises(ValueError):
                rank_candidates([self.healthy], forecasts)

    def test_rejects_foreign_profiles_and_reordered_axes(self):
        for other in (DelaySpace("other", SPACE.target_order),
                      DelaySpace(SPACE.profile, SPACE.target_order[::-1])):
            c = command(400, space=other)
            with self.assertRaises(ValueError):
                rank_candidates([self.healthy], [forecast(c)])
            with self.assertRaises(ValueError):
                rank_candidates([self.healthy, Observation(c, 1)], [forecast(command(50))])

    def test_rejects_invalid_forecasts_even_outside_eligible_set(self):
        f = forecast(command(800, 800))
        for fields in (dict(mean=math.nan), dict(z=math.inf), dict(z=1), dict(probability=0.75),
                       dict(latent_variance=-1), dict(predictive_variance=0.1), dict(probability=-0.1)):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                rank_candidates([self.expensive], [forecast(command(50)), replace(f, **fields)])

    def test_rejects_nonfinite_log_improvement(self):
        with self.assertRaises(FloatingPointError):
            rank_candidates([self.boundary], [forecast(command(50), -1e200)])
