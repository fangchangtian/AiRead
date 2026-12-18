"""Pure calculations within a single monotonic clock domain."""

from math import isfinite


def _finite(value: float) -> float:
    if type(value) not in (int, float):
        raise ValueError("Expected a finite time")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError("Time out of range") from exc
    if not isfinite(number):
        raise ValueError("Expected a finite time")
    return number


def remaining_seconds(*, deadline: float | None, now: float) -> float | None:
    now = _finite(now)
    if deadline is None:
        return None
    return max(0.0, _finite(_finite(deadline) - now))


def is_expired(*, deadline: float | None, now: float) -> bool:
    now = _finite(now)
    return deadline is not None and now >= _finite(deadline)


def effective_deadline(
    *, parent_deadline: float | None, timeout_seconds: float | None, now: float
) -> float | None:
    now = _finite(now)
    parent = None if parent_deadline is None else _finite(parent_deadline)
    if timeout_seconds is None:
        return parent
    duration = _finite(timeout_seconds)
    if duration <= 0:
        raise ValueError("Timeout must be positive")
    local = _finite(now + duration)
    return local if parent is None else min(parent, local)
