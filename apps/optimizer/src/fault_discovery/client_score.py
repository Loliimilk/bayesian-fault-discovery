"""Score classified client outcomes from one common observation window."""

from dataclasses import dataclass

TARGET_MS = 500
DEADLINE_MS = 5_000
NOMINAL_STARTS = 8 * 40
MIN_CONTROL_STARTS = 304


@dataclass(frozen=True)
class Window:
    """One operation. Supply starts independently of the classified outcomes.

    Pass issue=None only after checking coverage and accounting for every
    scheduling gap. Keep confirmed outcomes separate from unresolved starts.
    """

    starts: int
    failures: int
    success_ms: tuple[int, ...]
    issue: str | None


def score_operation(window: Window | None) -> dict:
    """Return diagnostic counts even when the evidence cannot support a score."""
    result = dict.fromkeys(("A", "F", "G", "H", "E", "J", "L_ms", "K", "D_op",
                            "P", "Z", "error_breach", "latency_breach"))
    if window is None:
        return {**result, "V": 0, "reason": "missing_window"}

    starts, failures, times = window.starts, window.failures, window.success_ms
    if any(type(n) is not int or n < 0 for n in (starts, failures)):
        raise ValueError("Starts and failures must be nonnegative integers")
    if not isinstance(times, tuple) or any(type(ms) is not int or not 0 <= ms <= DEADLINE_MS for ms in times):
        raise ValueError("Expected a tuple of successful durations in integer milliseconds from 0 to 5000")
    if window.issue is not None and (not isinstance(window.issue, str) or not window.issue.strip()):
        raise ValueError("An evidence issue requires a nonempty reason")

    successes = len(times)
    slow = sum(ms > TARGET_MS for ms in times)
    result.update(A=starts, F=failures, G=successes, H=slow,
                  P=max(0, NOMINAL_STARTS - starts) / NOMINAL_STARTS, Z=int(starts < MIN_CONTROL_STARTS))
    if window.issue is not None:
        return {**result, "V": 0, "reason": window.issue}
    if failures + successes != starts:
        reason = "unresolved_outcome" if failures + successes < starts else "excess_outcomes"
        return {**result, "V": 0, "reason": reason}
    if not starts:
        return {**result, "V": 1, "reason": "empty_window"}

    # Compare integer counts before converting the signed margins to ratios.
    error_breach = 100 * failures > starts
    deviation = (100 * failures - starts) / starts
    if successes:
        # Zero-based index of the nearest-rank p99, with no interpolation.
        p99 = sorted(times)[(99 * successes - 1) // 100]
        result.update(J=slow / successes, L_ms=p99, latency_breach=100 * slow > successes)
        deviation = max(deviation, (p99 - TARGET_MS) / TARGET_MS)

    return {**result, "V": 1, "reason": None, "E": failures / starts,
            "error_breach": error_breach, "K": int(error_breach or 100 * slow > successes), "D_op": deviation}


def score_trial(*, browse: Window | None, checkout: Window | None) -> dict:
    """Combine two operation scores only when both are available."""
    operations = {"browse": score_operation(browse), "checkout": score_operation(checkout)}
    breached = [op for op, row in operations.items() if row["K"] == 1]
    complete = all(row["D_op"] is not None for row in operations.values())
    return {
        "operations": operations,
        "breached_operations": breached,
        "K": int(bool(breached)) if complete else None,
        "D": max(row["D_op"] for row in operations.values()) if complete else None,
        "control_client_pass": complete and not breached and all(row["Z"] == 0 for row in operations.values()),
    }
