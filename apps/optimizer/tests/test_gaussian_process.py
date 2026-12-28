"""Analytic limits, two-route evidence and numerical failure boundaries."""
import math
import unittest
from unittest.mock import patch

import numpy as np

from fault_discovery import gaussian_process as gp
from fault_discovery.client_score import Window, score_trial
from fault_discovery.fault_space import DelaySpace
from fault_discovery.gaussian_process import GPParameters, Observation, predict


SPACE = DelaySpace("fixture", ("front", "worker", "db"))
A, B = tuple(SPACE.commands())[0:6:5]
HEALTHY = Window(320, 0, (200,) * 320, None)


def trial(browse=HEALTHY, checkout=HEALTHY, command=A):
    score = score_trial(browse=browse, checkout=checkout)
    score.update(run_id="run", mode="fault" if command.active_count else "control")
    archive = dict(archive_sha256="digest", score=score)
    result = dict(run_id="run", command_id=command.command_id, archive_sha256="digest",
                  start="confirmed", recovered=True, review_required=score["D"] is None,
                  budget_units=int(bool(command.active_count)),
                  K=score["K"], D=score["D"])
    return result, archive


class Training(unittest.TestCase):
    def test_worst_operation_in_either_position(self):
        slow = Window(320, 0, (1500,) * 320, None)
        for args in ((slow, HEALTHY), (HEALTHY, slow)):
            self.assertEqual(Observation.from_trial(A, *trial(*args)), Observation(A, 2))

    def test_all_failures_without_percentile(self):
        failed = Window(320, 320, (), None)
        self.assertEqual(Observation.from_trial(A, *trial(checkout=failed)), Observation(A, 99))

    def test_threshold_equality_and_complete_shortfall(self):
        boundary = Window(100, 1, (500,) * 99, None)
        self.assertEqual(Observation.from_trial(A, *trial(boundary)), Observation(A, 0))

    def test_missing_route_control_and_blocked_results(self):
        self.assertIsNone(Observation.from_trial(SPACE.control, *trial(command=SPACE.control)))
        for args in ((None, HEALTHY), (HEALTHY, None), (HEALTHY, Window(0, 0, (), None))):
            result, archive = trial(*args)
            result["review_required"] = False
            self.assertIsNone(Observation.from_trial(A, result, archive))
        for change in (dict(start="unknown"), dict(recovered=False), dict(review_required=True)):
            result, archive = trial()
            result.update(change)
            self.assertIsNone(Observation.from_trial(A, result, archive))

    def test_wrong_command_run_archive_or_combined_score(self):
        for change in (dict(command_id=B.command_id), dict(run_id="other"), dict(archive_sha256="other"),
                       dict(D=0), dict(K=1), dict(K=False), dict(budget_units=0)):
            result, archive = trial()
            result.update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                Observation.from_trial(A, result, archive)

    def test_inconsistent_route_scores(self):
        for value in (float("nan"), -1.01, 100, True, 0.1):
            result, archive = trial()
            archive["score"]["operations"]["browse"]["D_op"] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                Observation.from_trial(A, result, archive)

    def test_training_range(self):
        for value in (-1.001, 99.1, float("inf"), float("nan"), False, None, "1"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Observation(A, value)
        with self.assertRaises(ValueError):
            Observation(SPACE.control, 0)


class Posterior(unittest.TestCase):
    def test_one_point_closed_form_no_extra_jitter(self):
        params = GPParameters(SPACE)
        row, = predict([Observation(A, -1)], [A], params)
        divisor = 1 + 0.01 + 1e-8
        self.assertAlmostEqual(row.mean, -math.asinh(1) / divisor)
        self.assertAlmostEqual(row.latent_variance, 1 - 1 / divisor)
        self.assertAlmostEqual(row.predictive_variance, 1 - 1 / divisor + 0.01)
        self.assertAlmostEqual(row.z, row.mean / math.sqrt(row.predictive_variance))
        self.assertAlmostEqual(row.probability, 0.5 * math.erfc(-row.z / math.sqrt(2)), places=20)
        self.assertGreater(row.probability, 0)

    def test_shared_signal_independent_observation_errors(self):
        params = GPParameters(SPACE, overrides={A: 0.04})
        row, = predict([Observation(A, 1), Observation(A, -1)], [A], params)
        self.assertAlmostEqual(row.mean, 0, places=13)
        self.assertAlmostEqual(row.probability, 0.5, places=13)
        self.assertAlmostEqual(row.latent_variance, 1 - 2 / (2 + 0.04 + 1e-8))
        self.assertAlmostEqual(row.predictive_variance, row.latent_variance + 0.04)

    def test_candidate_noise_only_changes_future_uncertainty(self):
        rows = [Observation(A, 0.15)]
        low, = predict(rows, [B], GPParameters(SPACE))
        high, = predict(rows, [B], GPParameters(SPACE, overrides={B: 0.4}))
        self.assertEqual(low.mean, high.mean)
        self.assertEqual(low.latent_variance, high.latent_variance)
        self.assertLess(low.predictive_variance, high.predictive_variance)
        self.assertGreater(low.probability, high.probability)

    def test_ard_uses_named_axes_in_registry_order(self):
        first, second, third = tuple(SPACE.commands())[:15:5]
        model = [Observation(first, 1)]
        x, y = predict(model, (second, third), GPParameters(SPACE))
        self.assertAlmostEqual(x.mean, y.mean)
        x, y = predict(model, (second, third), GPParameters(SPACE, (0.5, 0.01, 0.9)))
        self.assertLess(x.mean, y.mean)

    def test_invalid_length_noise_and_foreign_overrides(self):
        for value in (0, -1, float("inf"), float("nan"), True, "0.5"):
            with self.subTest(value=value):
                for kwargs in (dict(lengths=(value, 1, 1)), dict(noise_variance=value),
                               dict(overrides={B: value})):
                    with self.assertRaises(ValueError):
                        GPParameters(SPACE, **kwargs)
        for kwargs in (dict(lengths=(0.5,)), dict(overrides={SPACE.control: 0.1}),
                       dict(overrides={next(DelaySpace("other", ("db",)).commands()): 0.1})):
            with self.assertRaises(ValueError):
                GPParameters(SPACE, **kwargs)

    def test_no_silent_axis_reordering_or_controls(self):
        foreign = next(DelaySpace("fixture", tuple(reversed(SPACE.target_order))).commands())
        for training, candidates in (([], [A]), ([Observation(A, 0)], []), ([None], [B]),
                                     ([Observation(foreign, 1)], [B]), ([Observation(A, 0)], [foreign]),
                                     ([Observation(A, 0)], [SPACE.control])):
            with self.assertRaises(ValueError):
                predict(training, candidates, GPParameters(SPACE))

    def test_fixed_profile_copies_input(self):
        scales, overrides = [1, 2, 3], {A: 0.1}
        params = GPParameters(SPACE, scales, overrides=overrides)
        scales.reverse()
        overrides.clear()
        self.assertEqual(params.lengths, (1, 2, 3))
        self.assertEqual(params.variance(A), 0.1)
        with self.assertRaises(TypeError):
            params.overrides[A] = 0.5

    def test_updated_data_change_predictions(self):
        training = [Observation(A, 0), Observation(B, 0)]
        candidate = tuple(SPACE.commands())[11]
        before, = predict(training, [candidate], GPParameters(SPACE))
        after, = predict([*training, Observation(candidate, 1)], [candidate], GPParameters(SPACE))
        self.assertEqual(before.probability, 0.5)
        self.assertGreater(after.probability, before.probability)
        self.assertLess(after.latent_variance, before.latent_variance)

    def test_invalid_variance_and_factorization_never_fall_back(self):
        args = [Observation(A, 0)], [B], GPParameters(SPACE)
        with patch.object(gp, "cholesky", side_effect=np.linalg.LinAlgError), self.assertRaises(np.linalg.LinAlgError):
            predict(*args)
        with patch.object(gp.np, "einsum", return_value=np.array([1 + 1e-12])):
            self.assertEqual(predict(*args)[0].latent_variance, 0)
        for value in (1.001, float("nan")):
            with patch.object(gp.np, "einsum", return_value=np.array([value])), self.assertRaises(FloatingPointError):
                predict(*args)


if __name__ == "__main__":
    unittest.main()
