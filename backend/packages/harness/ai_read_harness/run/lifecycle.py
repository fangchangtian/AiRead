from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType

from .exceptions import InvalidRunTransition, RunOwnershipLost


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"

    @property
    def terminal(self) -> bool:
        return self in _TERMINAL


_TERMINAL = frozenset(
    {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED, RunStatus.TIMED_OUT}
)
_ALLOWED_TRANSITIONS = MappingProxyType(
    {
        RunStatus.QUEUED: frozenset(
            {RunStatus.RUNNING, RunStatus.CANCELLED, RunStatus.FAILED}
        ),
        RunStatus.RUNNING: _TERMINAL,
        **{status: frozenset() for status in _TERMINAL},
    }
)


def validate_transition(current: RunStatus, target: RunStatus) -> None:
    if not isinstance(current, RunStatus) or not isinstance(target, RunStatus):
        raise InvalidRunTransition("Expected two RunStatus members")
    if target not in _ALLOWED_TRANSITIONS[current]:
        raise InvalidRunTransition(f"{current.value} -> {target.value}")


def resolve_run_status(
    current: RunStatus,
    *,
    authorized: bool,
    now: datetime,
    deadline_at: datetime | None = None,
    cancel_requested_at: datetime | None = None,
    completed: bool = False,
    failed: bool = False,
) -> RunStatus:
    """Decide from facts read atomically by the authority, without performing I/O.

    Authorization can come from a live attempt or an independent management action.
    Returning the current status never authorizes a write or duplicate event.
    """
    if not isinstance(current, RunStatus):
        raise InvalidRunTransition("Expected RunStatus")
    if current.terminal:
        return current
    if authorized is not True:
        raise RunOwnershipLost()
    if type(completed) is not bool or type(failed) is not bool:
        raise ValueError("Expected boolean workflow facts")
    for time in (now, deadline_at, cancel_requested_at):
        if time is not None and (
            not isinstance(time, datetime) or time.utcoffset() is None
        ):
            raise ValueError("Expected timezone-aware timestamps")
    if now is None:
        raise ValueError("Missing authority time")
    now = now.astimezone(UTC)
    deadline = None if deadline_at is None else deadline_at.astimezone(UTC)
    cancel = (
        None if cancel_requested_at is None else cancel_requested_at.astimezone(UTC)
    )
    if cancel is not None and cancel > now:
        raise ValueError("Cancellation has not yet been accepted")
    if current is RunStatus.QUEUED and deadline is not None:
        raise ValueError("Queued runs cannot have an active deadline")
    if cancel is not None and (deadline is None or cancel < deadline):
        target = RunStatus.CANCELLED
    elif deadline is not None and now >= deadline:
        target = RunStatus.TIMED_OUT
    elif failed:
        target = RunStatus.FAILED
    elif completed:
        target = RunStatus.COMPLETED
    else:
        return current
    validate_transition(current, target)
    return target
