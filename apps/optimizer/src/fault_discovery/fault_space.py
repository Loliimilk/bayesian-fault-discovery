"""Canonical delay commands over a fixed, ordered target registry."""
from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import sha256
from itertools import combinations, product
import json
from math import comb, sqrt


LEVELS_MS = (0, 50, 150, 400, 800, 1500)
REFERENCE_MS = LEVELS_MS[-1]
MAX_ACTIVE = 2
VERSION = "delay-v1"


def _cost(n: int, active: int, squared_ms: int) -> float:
    """Equal weights for the affected fraction and normalized RMS delay."""
    return active / (2 * n) + sqrt(squared_ms / n) / (2 * REFERENCE_MS)


def _names(values):
    if not isinstance(values, (tuple, list)) or not values:
        raise ValueError("Expected a nonempty list or tuple of target names")
    if any(type(name) is not str or not name or name.strip() != name for name in values):
        raise ValueError("Expected nonempty target names without surrounding whitespace")
    if len(set(values)) != len(values):
        raise ValueError("Duplicate target")
    return tuple(values)


def counts(size: int) -> dict[str, int]:
    """Count nonzero commands for a selection of distinct targets."""
    if type(size) is not int or size < 1:
        raise ValueError("Expected a positive target count")
    levels = len(LEVELS_MS) - 1
    singles = size * levels
    pairs = comb(size, 2) * levels**2
    return {"singles": singles, "pairs": pairs, "total": singles + pairs}


@dataclass(frozen=True, slots=True)
class DelaySpace:
    profile: str
    target_order: tuple[str, ...]

    def __post_init__(self):
        if type(self.profile) is not str or not self.profile or self.profile.strip() != self.profile:
            raise ValueError("Expected a profile name")
        object.__setattr__(self, "target_order", _names(self.target_order))

    def selection(self, targets=None) -> tuple[str, ...]:
        """Resolve membership without letting a ranking reorder the coordinates."""
        if targets is None:
            return self.target_order
        names = set(_names(targets))
        if not names.issubset(self.target_order):
            raise ValueError("Unknown target in selection")
        return tuple(name for name in self.target_order if name in names)

    @property
    def cost_cap(self) -> float:
        """One maximum delay, always normalized over the entire registry."""
        return _cost(len(self.target_order), 1, REFERENCE_MS**2)

    @property
    def control(self) -> "DelayCommand":
        return DelayCommand(self, (0,) * len(self.target_order))

    def commands(self, targets=None) -> Iterator["DelayCommand"]:
        """Visit only one- and two-target supports, then assign positive doses."""
        selected = set(self.selection(targets))
        indices = [i for i, name in enumerate(self.target_order) if name in selected]
        for width in range(1, MAX_ACTIVE + 1):
            for positions in combinations(indices, width):
                for doses in product(LEVELS_MS[1:], repeat=width):
                    vector = [0] * len(self.target_order)
                    for i, dose in zip(positions, doses):
                        vector[i] = dose
                    yield DelayCommand(self, tuple(vector))


@dataclass(frozen=True, slots=True)
class DelayCommand:
    space: DelaySpace
    delays_ms: tuple[int, ...]

    def __post_init__(self):
        if (type(self.delays_ms) is not tuple or len(self.delays_ms) != len(self.space.target_order)
                or any(type(ms) is not int or ms not in LEVELS_MS for ms in self.delays_ms)):
            raise ValueError("Expected a full vector of exact integer delay levels in milliseconds")
        if self.active_count > MAX_ACTIVE:
            raise ValueError("At most two targets may receive a delay")

    @property
    def active_count(self) -> int:
        return sum(ms != 0 for ms in self.delays_ms)

    @property
    def sum_sq_ms2(self) -> int:
        return sum(ms * ms for ms in self.delays_ms)

    @property
    def cost(self) -> float:
        return _cost(len(self.space.target_order), self.active_count, self.sum_sq_ms2)

    @property
    def within_cap(self) -> bool:
        """Classify nonzero commands without rounding either side of the cutoff."""
        k = self.active_count
        if k == 0:
            return False
        if k == 1:
            return True  # The largest allowed single delay defines the inclusive cap.
        n = len(self.space.target_order)
        # For a pair, C <= C* iff (n + 1) M^2 - n sum(d_i^2) >= 2 M^2 sqrt(n).
        # Reject a negative left side before squaring both sides.
        gap = (n + 1) * REFERENCE_MS**2 - n * self.sum_sq_ms2
        return gap >= 0 and gap**2 >= 4 * n * REFERENCE_MS**4

    def delays_seconds(self, targets=None) -> dict[str, float]:
        """Export one value per controller target, including inactive zeros."""
        selected = self.space.selection(targets)
        doses = dict(zip(self.space.target_order, self.delays_ms, strict=True))
        if any(ms and name not in selected for name, ms in doses.items()):
            raise ValueError("Controller selection would discard an active target")
        return {name: doses[name] / 1000 for name in selected}

    @property
    def command_id(self) -> str:
        # Bind the vector to its coordinate meanings, independently of any filter.
        registry = json.dumps([self.space.profile, self.space.target_order], separators=(",", ":"))
        key = sha256(registry.encode("ascii")).hexdigest()
        return f"{VERSION}:{key}:" + ",".join(map(str, self.delays_ms))
