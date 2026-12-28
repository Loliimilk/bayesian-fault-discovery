"""Cross-check every marginal with scalar covariances and a general LU solve."""
import json
import math
from pathlib import Path
import unittest

import numpy as np

from fault_discovery.fault_space import DelaySpace
from fault_discovery.gaussian_process import GPParameters, Observation, predict


def store_space():
    path = Path(__file__).resolve().parents[3] / "contracts/targets.json"
    registry = json.loads(path.read_bytes())
    return DelaySpace(registry["profile"], tuple(t["name"] for t in registry["targets"]))


def history(space, size):
    grid = list(space.commands())
    # Spread the anchors across single and paired faults, independently of predictions.
    values = (-1, 0, 0.25, 99, -0.5, 0.6, 3, -0.125, 0.05, 0.9)
    return [Observation(grid[i * len(grid) // size], values[i % len(values)]) for i in range(size)]


def compare(space, *, varied, size=10):
    commands = list(space.commands())
    rows = history(space, size)
    axes = range(len(space.target_order))
    scales = tuple(0.15 + i / 12 if varied else 0.5 for i in axes)
    variance = {c: 0.003 + (i % 7) * 0.004 if varied else 0.01 for i, c in enumerate(commands)}
    settings = GPParameters(space, scales, overrides=variance) if varied else GPParameters(space)
    predictions = predict(rows, commands, settings)

    def kernel(a, b):
        distance = math.hypot(*((a.delays_ms[i] - b.delays_ms[i]) / (1500 * scales[i]) for i in axes))
        t = math.sqrt(5) * distance
        return math.exp(-t) * (1 + t + (5 / 3) * distance**2)

    # Solve all right-hand sides directly, without the model's Cholesky factor.
    gram = [[kernel(a.command, b.command) + (variance[a.command] + 1e-8 if i == j else 0)
             for j, b in enumerate(rows)] for i, a in enumerate(rows)]
    cross = np.array([[kernel(row.command, c) for c in commands] for row in rows])
    coefficients = np.linalg.solve(gram, cross)
    observations = [math.asinh(row.deviation) for row in rows]
    errors = dict.fromkeys(("mean", "latent_variance", "predictive_variance", "probability"), 0.0)
    for index, (candidate, forecast) in enumerate(zip(commands, predictions, strict=True)):
        if candidate != forecast.command:
            raise AssertionError("Candidate order changed")
        weights = coefficients[:, index]
        mean = math.fsum(w * y for w, y in zip(weights, observations))
        signal = 1 - math.fsum(w * k for w, k in zip(weights, cross[:, index]))
        future = signal + variance[candidate]
        probability = math.erfc(-mean / math.sqrt(2 * future)) / 2
        for key, target in zip(errors, (mean, signal, future, probability), strict=True):
            error = abs(getattr(forecast, key) - target)
            if not math.isfinite(error):
                raise AssertionError("Nonfinite reference comparison")
            errors[key] = max(error, errors[key])
    return len(predictions), errors


class Reference(unittest.TestCase):
    def test_all_store_predictions(self):
        for varied in (False, True):
            with self.subTest(varied=varied):
                count, errors = compare(store_space(), varied=varied)
                self.assertEqual(count, 1430)
                self.assertLess(max(errors.values()), 1e-10)

    def test_small_custom_registry(self):
        space = DelaySpace("custom", ("edge", "worker", "ledger"))
        count, errors = compare(space, varied=True)
        self.assertEqual(count, 90)
        self.assertLess(max(errors.values()), 1e-10)

    def test_filtered_prediction_matches_same_full_grid_rows(self):
        space = store_space()
        settings = GPParameters(space)
        self.assertEqual(len(settings.lengths), 11)
        training = history(space, 10)
        full = {p.command: p for p in predict(training, space.commands(), settings)}
        selection = tuple(space.commands(space.target_order[::3]))
        filtered = predict(training, reversed(selection), settings)
        self.assertEqual(len(filtered), 170)
        for command, row in zip(reversed(selection), filtered, strict=True):
            self.assertEqual(row.command, command)
            for key in ("mean", "latent_variance", "predictive_variance", "probability"):
                self.assertAlmostEqual(getattr(row, key), getattr(full[command], key), places=11)


if __name__ == "__main__":
    unittest.main()
