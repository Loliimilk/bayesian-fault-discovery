"""Rank the remaining delay commands in a preassigned tie order."""
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from math import isclose, isfinite, sqrt

import numpy as np
from scipy.special import log_ndtr, ndtr

from .fault_space import DelayCommand
from .gaussian_process import Observation, Prediction


SCORE_DECIMALS = 12


@dataclass(frozen=True, slots=True)
class RankedCandidate:
    prediction: Prediction
    score: float
    sort_key: float


@dataclass(frozen=True, slots=True)
class Ranking:
    phase: str
    best_cost: float | None
    ordered: tuple[RankedCandidate, ...]
    ties: int

    @property
    def winner(self) -> RankedCandidate:
        return self.ordered[0]


def _validate(rows, forecasts):
    if not rows or not all(isinstance(row, Observation) for row in rows):
        raise ValueError("Expected usable observations")
    space = rows[0].command.space
    if any(row.command.space != space for row in rows):
        raise ValueError("Observations must share one ordered delay space")
    seen = {row.command for row in rows}
    for forecast in forecasts:
        if not isinstance(forecast, Prediction):
            raise ValueError("Expected a prediction per remaining command")
        command = forecast.command
        if (not isinstance(command, DelayCommand) or command.space != space
                or not command.active_count or command in seen):
            raise ValueError("Expected distinct unobserved faults in the same delay space")
        seen.add(command)
        latent, future = forecast.latent_variance, forecast.predictive_variance
        z, p = forecast.z, forecast.probability
        if (not all(isfinite(x) for x in (forecast.mean, latent, future, z, p))
                or not 0 <= latent <= 1 or future <= 0 or future < latent or not 0 <= p <= 1
                or not isclose(z, forecast.mean / sqrt(future), rel_tol=1e-12)
                or not isclose(p, ndtr(z), rel_tol=1e-12, abs_tol=1e-15)):
            raise ValueError("Inconsistent posterior prediction")


def _stage(best, forecasts):
    if best is None:
        return "first", forecasts
    if not best.within_cap:
        bounded = tuple(f for f in forecasts if f.command.within_cap)
        if bounded:
            return "cap", bounded
    cheaper = tuple(f for f in forecasts if f.command.cost < best.cost)
    if cheaper:
        return "improve", cheaper
    return "coverage", forecasts


def rank_candidates(observations: Iterable[Observation], predictions: Sequence[Prediction]) -> Ranking:
    """Rank eligible forecasts. The caller excludes all attempts, even unusable ones."""
    if not isinstance(predictions, Sequence) or not predictions:
        raise ValueError("Expected a nonempty ordered sequence of predictions")
    rows, forecasts = tuple(observations), tuple(predictions)
    _validate(rows, forecasts)
    breaches = (row.command for row in rows if row.deviation > 0)
    best = min(breaches, key=lambda command: command.cost, default=None)
    phase, eligible = _stage(best, forecasts)
    cost = best.cost if best is not None else None

    if phase == "coverage":
        scores = np.array([f.latent_variance for f in eligible], dtype=float)
    else:
        # z preserves probability order even when the CDF rounds to zero or one.
        scores = np.array([f.z for f in eligible], dtype=float)
        if phase == "improve":
            gains = np.array([cost - f.command.cost for f in eligible])
            scores = log_ndtr(scores) + np.log(gains)

    with np.errstate(over="raise", invalid="raise"):
        keys = np.round(scores, decimals=SCORE_DECIMALS)
    if not np.isfinite(keys).all():
        raise FloatingPointError("Nonfinite acquisition score")
    order = np.argsort(-keys, kind="stable")
    ranked = tuple(RankedCandidate(eligible[i], float(scores[i]), float(keys[i])) for i in order)
    ties = int(np.count_nonzero(keys == ranked[0].sort_key))
    return Ranking(phase, cost, ranked, ties)
