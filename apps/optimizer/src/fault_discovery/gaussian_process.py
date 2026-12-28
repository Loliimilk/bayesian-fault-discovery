"""Fixed-parameter Gaussian process for the next usable two-operation trial."""
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from math import asinh, isfinite
from numbers import Real
from types import MappingProxyType

import numpy as np
from scipy.linalg import cholesky, solve_triangular
from scipy.spatial.distance import cdist
from scipy.special import ndtr

from .fault_space import DelayCommand, DelaySpace, REFERENCE_MS


JITTER = 1e-8
VARIANCE_TOLERANCE = 1e-10


def _number(value):
    if isinstance(value, bool) or not isinstance(value, Real) or not isfinite(value):
        raise ValueError("Expected a finite real number")
    return float(value)


def _positive(value):
    number = _number(value)
    if number <= 0:
        raise ValueError("Expected a positive length scale or noise variance")
    return number


def _check_command(command, space):
    if not isinstance(command, DelayCommand) or command.space != space or not command.active_count:
        raise ValueError("Expected a nonzero command in the same ordered delay space")


@dataclass(frozen=True, slots=True)
class Observation:
    """One trial score in the original signed deviation units."""

    command: DelayCommand
    deviation: float

    def __post_init__(self):
        if not isinstance(self.command, DelayCommand) or not self.command.active_count:
            raise ValueError("A training observation requires a nonzero command")
        value = _number(self.deviation)
        if not -1 <= value <= 99:
            raise ValueError("Signed deviation outside the client score range")
        object.__setattr__(self, "deviation", value)

    @classmethod
    def from_trial(cls, command: DelayCommand, result: dict, archive: dict) -> "Observation | None":
        """Read a final receipt and its independently verified archive replay."""
        score = archive["score"]
        if (result["command_id"] != command.command_id or result["run_id"] != score["run_id"]
                or result["archive_sha256"] != archive["archive_sha256"]
                or score["mode"] != ("fault" if command.active_count else "control")):
            raise ValueError("Trial identity mismatch")
        if (not command.active_count or result["start"] != "confirmed" or result["recovered"] is not True
                or result["review_required"] is not False):
            return None
        if type(result["budget_units"]) is not int or result["budget_units"] != 1:
            raise ValueError("Expected one charged fault trial")
        routes = [score["operations"][name] for name in ("browse", "checkout")]
        if any(row["V"] != 1 or row["D_op"] is None or row["K"] is None for row in routes):
            return None
        values = [_number(row["D_op"]) for row in routes]
        if any(not -1 <= d <= 99 or type(row["K"]) is not int or row["K"] != int(d > 0)
               for d, row in zip(values, routes)):
            raise ValueError("Inconsistent operation score")
        worst = max(values)
        if any(_number(row["D"]) != worst or type(row["K"]) is not int or row["K"] != int(worst > 0)
               for row in (result, score)):
            raise ValueError("Inconsistent two-operation score")
        return cls(command, worst)


@dataclass(frozen=True, slots=True)
class GPParameters:
    """Fixed ARD lengths in registry order and observation variances in asinh units."""

    space: DelaySpace
    lengths: tuple[float, ...] | None = None
    noise_variance: float = 0.01
    overrides: Mapping[DelayCommand, float] = field(default_factory=dict)

    def __post_init__(self):
        n = len(self.space.target_order)
        lengths = (0.5,) * n if self.lengths is None else self.lengths
        if not isinstance(lengths, (tuple, list)) or len(lengths) != n:
            raise ValueError("Expected one length scale for each registry target")
        object.__setattr__(self, "lengths", tuple(_positive(value) for value in lengths))
        object.__setattr__(self, "noise_variance", _positive(self.noise_variance))
        if not isinstance(self.overrides, Mapping):
            raise ValueError("Expected variances keyed by delay command")
        noise = {}
        for command, variance in self.overrides.items():
            _check_command(command, self.space)
            noise[command] = _positive(variance)
        object.__setattr__(self, "overrides", MappingProxyType(noise))

    def variance(self, command):
        return self.overrides.get(command, self.noise_variance)


@dataclass(frozen=True, slots=True)
class Prediction:
    command: DelayCommand
    mean: float
    latent_variance: float
    predictive_variance: float
    z: float
    probability: float


def _coordinates(commands, params):
    for command in commands:
        _check_command(command, params.space)
    doses = np.asarray([c.delays_ms for c in commands], dtype=np.float64)
    return (doses / REFERENCE_MS) / np.asarray(params.lengths)


def _kernel(left, right):
    r = np.sqrt(5.0) * cdist(left, right, metric="euclidean")
    return (1 + r + r * r / 3) * np.exp(-r)


def predict(observations: Iterable[Observation], candidates: Iterable[DelayCommand],
            params: GPParameters) -> tuple[Prediction, ...]:
    """Condition once, returning marginal predictions in the requested order."""
    rows, commands = tuple(observations), tuple(candidates)
    if not rows or not all(isinstance(row, Observation) for row in rows):
        raise ValueError("Expected usable training observations")
    if not commands:
        raise ValueError("Expected at least one prediction target")
    training = [row.command for row in rows]
    response = np.asarray([asinh(row.deviation) for row in rows])
    with np.errstate(over="raise", divide="raise", invalid="raise"):
        x = _coordinates(training, params)
        t = _coordinates(commands, params)
        gram = _kernel(x, x)
        # Repeated inputs share signal but each trial has its own measurement noise.
        gram[np.diag_indices(len(rows))] += np.array([params.variance(c) for c in training]) + JITTER
        lower = cholesky(gram, lower=True)
        weights = solve_triangular(lower, response, lower=True)
        # Only the training-by-candidate block is needed for marginal variances.
        solved = solve_triangular(lower, _kernel(x, t), lower=True)
        mean = weights @ solved
        latent = 1 - np.einsum("ij,ij->j", solved, solved)
        if np.any(latent < -VARIANCE_TOLERANCE):
            raise FloatingPointError("Negative latent variance beyond roundoff")
        latent = np.maximum(0, latent)
        future = latent + np.array([params.variance(c) for c in commands])
        z = mean / np.sqrt(future)
        probability = ndtr(z)
    if not np.isfinite([mean, latent, future, z, probability]).all():
        raise FloatingPointError("Nonfinite posterior")
    return tuple(Prediction(c, float(m), float(v), float(w), float(s), float(p))
                 for c, m, v, w, s, p in zip(commands, mean, latent, future, z, probability, strict=True))
