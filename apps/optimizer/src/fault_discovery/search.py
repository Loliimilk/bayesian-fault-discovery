"""Budgeted Bayesian, random and grid search over the same delay commands."""
from abc import ABC, abstractmethod
from dataclasses import dataclass

import numpy as np

from .acquisition import SCORE_DECIMALS, RankedCandidate, rank_candidates
from .fault_space import DelayCommand, DelaySpace
from .gaussian_process import GPParameters, Observation, Prediction, predict
from .grid import grid_order


def permutation(space: DelaySpace, *, seed: int, targets=None) -> tuple[DelayCommand, ...]:
    """Restrict a single full-grid permutation so shared commands keep their order."""
    if type(seed) is not int or not 0 <= seed < 2**32:
        raise ValueError("Expected an unsigned 32-bit seed")
    selected = space.selection(targets)
    grid = tuple(space.commands())
    order = np.random.Generator(np.random.PCG64(seed)).permutation(len(grid))
    allowed = set(space.commands(selected)) if selected != space.target_order else None
    return tuple(grid[i] for i in order if allowed is None or grid[i] in allowed)


@dataclass(frozen=True, slots=True)
class FirstModel:
    """Immutable reference forecasts in tie order and the full initial ranking."""

    predictions: tuple[Prediction, ...]
    order: tuple[DelayCommand, ...]


@dataclass(frozen=True, slots=True)
class Decision:
    command: DelayCommand
    phase: str
    training: tuple[int, ...]
    remaining: int
    eligible: int
    best_cost: float | None
    selected: RankedCandidate | None = None
    ties: int | None = None
    frozen: DelayCommand | None = None
    shadow: RankedCandidate | None = None


@dataclass(frozen=True, slots=True)
class Attempt:
    run_id: str
    decision: Decision
    observation: Observation | None
    review_required: bool


def _initial_model(rows, pool, params):
    forecasts = predict(rows, pool, params)
    ranking = rank_candidates(rows, forecasts)
    head = tuple(entry.prediction.command for entry in ranking.ordered)
    eligible = set(head)
    # A later phase may need points that were initially ineligible.
    tail = [f for f in forecasts if f.command not in eligible]
    tail.sort(key=lambda f: -np.round(f.latent_variance, SCORE_DECIMALS))
    return FirstModel(forecasts, head + tuple(f.command for f in tail)), ranking


class _BudgetedSearch(ABC):
    """One ledger and one pending decision per independent search."""

    def __init__(self, order: tuple[DelayCommand, ...], *, budget: int, targets: tuple[str, ...]):
        if type(budget) is not int or not 1 <= budget <= len(order):
            raise ValueError("Budget must fit the selected set of nonzero commands")
        self._targets = targets
        self._order = order
        self._budget = budget
        self._attempts: list[Attempt] = []
        self._pending: Decision | None = None

    @property
    def budget(self) -> int:
        return self._budget

    @property
    def targets(self) -> tuple[str, ...]:
        return self._targets

    @property
    def order(self) -> tuple[DelayCommand, ...]:
        return self._order

    @property
    def attempts(self) -> tuple[Attempt, ...]:
        return tuple(self._attempts)

    @property
    def remaining(self) -> tuple[DelayCommand, ...]:
        tried = {a.decision.command for a in self._attempts}
        return tuple(c for c in self.order if c not in tried)

    @property
    def observations(self) -> tuple[Observation, ...]:
        return tuple(a.observation for a in self._attempts if a.observation is not None)

    @property
    def first_model(self) -> FirstModel | None:
        return None

    def suggest(self) -> Decision | None:
        """Return the same pending decision until it is observed."""
        if self._pending is not None:
            return self._pending
        if len(self._attempts) >= self.budget or (self._attempts and self._attempts[-1].review_required):
            return None
        self._pending = self._choose()
        return self._pending

    @abstractmethod
    def _choose(self) -> Decision:
        """Choose a command after the budget and review gates pass."""

    def _next_in_order(self, phase: str) -> Decision:
        index = len(self._attempts)
        left = len(self.order) - index
        return Decision(self.order[index], phase, training=(), remaining=left,
                        eligible=left, best_cost=None)

    def observe(self, command: DelayCommand, deviation: float | None, *, run_id: str) -> None:
        """Record one already adjudicated offline outcome. None spends one attempt."""
        self._record(command, deviation, run_id, review=False)

    def observe_trial(self, result: dict, archive: dict) -> None:
        """Consume a final guarded receipt and its independently verified archive replay."""
        if self._pending is None:
            raise ValueError("No outstanding decision")
        command = self._pending.command
        review = archive["score"]["D"] is None or bool(archive["telemetry_problems"])
        if (result["start"] != "confirmed" or result["recovered"] is not True
                or type(result["budget_units"]) is not int or result["budget_units"] != 1
                or result["review_required"] is not review or result["C"] != command.cost
                or result["control_pass"] is not None):
            raise ValueError("Expected a confirmed, recovered fault receipt with matching cost")
        row = Observation.from_trial(command, result, archive)
        self._record(command, row.deviation if row else None, result["run_id"],
                     review=result["review_required"] or row is None)

    def _record(self, command, deviation, run_id, *, review):
        if self._pending is None or command != self._pending.command:
            raise ValueError("Expected the outstanding command")
        if (not isinstance(run_id, str) or not run_id.strip()
                or any(a.run_id == run_id for a in self._attempts)):
            raise ValueError("Expected a unique run ID")
        row = None if deviation is None else Observation(command, deviation)
        self._attempts.append(Attempt(run_id, self._pending, row, review))
        self._pending = None


class _SeededSearch(_BudgetedSearch):
    def __init__(self, space: DelaySpace, *, budget: int, seed: int, targets=None):
        if not isinstance(space, DelaySpace):
            raise ValueError("Expected a delay space")
        selected = space.selection(targets)
        order = permutation(space, seed=seed, targets=selected)
        super().__init__(order, budget=budget, targets=selected)
        self._seed = seed

    @property
    def seed(self) -> int:
        return self._seed


class GridSearch(_BudgetedSearch):
    """Follow a fixed traversal of the full grid without observing scores for selection."""

    def __init__(self, space: DelaySpace, *, budget: int):
        super().__init__(grid_order(space), budget=budget, targets=space.target_order)

    def _choose(self) -> Decision:
        return self._next_in_order("grid")


class RandomSearch(_SeededSearch):
    """Uniform sampling without replacement, independent of trial scores."""

    def _choose(self) -> Decision:
        return self._next_in_order("random")


class ClientSearch(_SeededSearch):
    """Bayesian search with a seeded start and two first-fit references."""

    def __init__(self, params: GPParameters, *, budget: int, seed: int, targets=None):
        if not isinstance(params, GPParameters):
            raise ValueError("Expected fixed GP parameters")
        super().__init__(params.space, budget=budget, seed=seed, targets=targets)
        self._params = params
        self._first: FirstModel | None = None

    @property
    def params(self) -> GPParameters:
        return self._params

    @property
    def first_model(self) -> FirstModel | None:
        return self._first

    def _choose(self) -> Decision:
        pool = self.remaining
        rows = self.observations
        training = tuple(i for i, a in enumerate(self._attempts, 1) if a.observation is not None)
        if len(rows) < 2:
            best = rows[0].command.cost if rows and rows[0].deviation > 0 else None
            return Decision(pool[0], "start", training, len(pool), len(pool), best)

        if self._first is None:
            self._first, ranking = _initial_model(rows, pool, self.params)
            frozen = self._first.order[0]
            shadow = ranking.winner
        else:
            untried = set(pool)
            frozen = next(c for c in self._first.order if c in untried)
            original = tuple(f for f in self._first.predictions if f.command in untried)
            # Same incumbent and eligible set, changing only the posterior.
            reference = rank_candidates(rows, original)
            shadow = reference.winner
            ranking = reference if len(rows) == 2 else rank_candidates(
                rows, predict(rows, pool, self.params))
        return Decision(
            ranking.winner.prediction.command, ranking.phase, training, len(pool),
            len(ranking.ordered), ranking.best_cost, ranking.winner, ranking.ties, frozen, shadow)


class FrozenSearch(ClientSearch):
    """Fit once to this search's own initial observations, then exhaust that ranking."""

    def _choose(self) -> Decision:
        if self._first is None:
            initial = super()._choose()
            if self._first is None:
                return initial
        remaining = set(self.remaining)
        command = next(c for c in self._first.order if c in remaining)
        training = tuple(i for i, a in enumerate(self._attempts, 1) if a.observation is not None)[:2]
        return Decision(command, "frozen", training, len(remaining), len(remaining),
                        best_cost=None, frozen=command)
