from datetime import UTC, datetime, timedelta, timezone
from itertools import product
from sys import float_info

import pytest
from ai_read_harness.exceptions import ExecutionTimeoutError, RunControlError
from ai_read_harness.run.attempt import RunAttemptOutcome as Outcome
from ai_read_harness.run.attempt import RunAttemptRecord
from ai_read_harness.run.context import RunContext
from ai_read_harness.run.deadline import (
    effective_deadline,
    is_expired,
    remaining_seconds,
)
from ai_read_harness.run.exceptions import (
    InvalidRunTransition,
    RunCancellationRequested,
    RunOwnershipLost,
)
from ai_read_harness.run.lifecycle import (
    RunStatus as S,
)
from ai_read_harness.run.lifecycle import (
    resolve_run_status,
    validate_transition,
)
from pydantic import ValidationError

NOW = datetime(2026, 1, 1, tzinfo=UTC)
BEFORE = NOW - timedelta(seconds=1)
AFTER = NOW + timedelta(seconds=1)
TERMINAL = {S.COMPLETED, S.CANCELLED, S.FAILED, S.TIMED_OUT}


@pytest.mark.parametrize("source,target", list(product(S, repeat=2)))
def test_transitions(source, target):
    assert set(S) == TERMINAL | {S.QUEUED, S.RUNNING}
    assert source.value == source.name.lower()
    assert source.terminal == (source in TERMINAL)
    if (source == S.QUEUED and target in {S.RUNNING, S.FAILED, S.CANCELLED}) or (
        source == S.RUNNING and target in TERMINAL
    ):
        validate_transition(source, target)
    else:
        with pytest.raises(InvalidRunTransition):
            validate_transition(source, target)


def test_no_string_bypass_or_terminal_overwrite():
    for a, b in [("queued", S.RUNNING), (S.RUNNING, "completed")]:
        with pytest.raises(InvalidRunTransition):
            validate_transition(a, b)
    for status in TERMINAL:
        assert (
            resolve_run_status(status, now=NOW, authorized=False, failed=True) is status
        )
    with pytest.raises(RunOwnershipLost):
        resolve_run_status(
            S.RUNNING, now=NOW, authorized=False, cancel_requested_at=BEFORE
        )


@pytest.mark.parametrize(
    "facts,expected",
    [
        ({}, S.RUNNING),
        ({"completed": True}, S.COMPLETED),
        ({"completed": True, "failed": True}, S.FAILED),
        ({"deadline_at": NOW, "completed": True}, S.TIMED_OUT),
        (
            {"deadline_at": NOW, "cancel_requested_at": BEFORE, "failed": True},
            S.CANCELLED,
        ),
        ({"deadline_at": NOW, "cancel_requested_at": NOW}, S.TIMED_OUT),
        ({"deadline_at": BEFORE, "cancel_requested_at": NOW}, S.TIMED_OUT),
        ({"deadline_at": AFTER, "cancel_requested_at": NOW}, S.CANCELLED),
        ({"cancel_requested_at": NOW, "completed": True}, S.CANCELLED),
    ],
)
def test_authority_arbitration(facts, expected):
    assert resolve_run_status(S.RUNNING, authorized=True, now=NOW, **facts) is expected


def test_authoritative_times():
    for facts in [
        {"deadline_at": NOW.replace(tzinfo=None)},
        {"cancel_requested_at": AFTER},
    ]:
        with pytest.raises(ValueError):
            resolve_run_status(S.RUNNING, authorized=True, now=NOW, **facts)
    with pytest.raises(ValueError):
        resolve_run_status(S.QUEUED, authorized=True, now=NOW, deadline_at=NOW)
    assert (
        resolve_run_status(S.QUEUED, authorized=True, now=NOW, failed=True) is S.FAILED
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"run_id": "run A"},
        {"run_id": ""},
        {"attempt": None},
        {"attempt": 0},
        {"attempt": True},
        {"attempt": 1.0},
        {"deadline": True},
        {"deadline": float("nan")},
        {"deadline": float("inf")},
        {"thread_id": "x"},
        {"config_version": "v"},
        {"parent_run_id": "p"},
    ],
)
def test_strict_run_context(changes):
    with pytest.raises(ValidationError):
        RunContext(**({"run_id": "local", "attempt": 1, "deadline": None} | changes))


def test_deadline_required_and_context_immutable():
    with pytest.raises(ValidationError):
        RunContext(run_id="run", attempt=1)
    with pytest.raises(ValidationError):
        RunContext(run_id="run", deadline=None)
    c = RunContext(run_id="run", attempt=1, deadline=-1)
    assert c.remaining_seconds(now=-3) == 2
    assert c.is_expired(now=-1)
    assert c.remaining_seconds(now=2) == 0
    with pytest.raises(ValidationError):
        c.attempt = 2


@pytest.mark.parametrize(
    "parent,duration,expected",
    [
        (None, None, None),
        (None, 3, 13),
        (8, 4, 8),
        (11, None, 11),
        (14, 3, 13),
        (13, 3, 13),
    ],
)
def test_deadline_composition(parent, duration, expected):
    assert (
        effective_deadline(parent_deadline=parent, timeout_seconds=duration, now=10)
        == expected
    )
    assert remaining_seconds(deadline=None, now=0) is None
    assert not is_expired(deadline=None, now=0)


@pytest.mark.parametrize("invalid", [True, "10", float("inf"), float("nan"), 10**500])
def test_invalid_clock_inputs(invalid):
    for f in [remaining_seconds, is_expired]:
        with pytest.raises(ValueError):
            f(deadline=None, now=invalid)
        with pytest.raises(ValueError):
            f(deadline=invalid, now=0)
    with pytest.raises(ValueError):
        effective_deadline(parent_deadline=None, now=1, timeout_seconds=invalid)


def test_duration_bounds():
    for duration in [0, -1, float_info.max]:
        with pytest.raises(ValueError):
            effective_deadline(
                parent_deadline=None, now=float_info.max, timeout_seconds=duration
            )
    with pytest.raises(ValueError):
        remaining_seconds(deadline=float_info.max, now=-float_info.max)


@pytest.mark.parametrize("outcome", list(Outcome))
def test_attempt_round_trip(outcome):
    start = NOW.astimezone(timezone(timedelta(hours=8)))
    record = RunAttemptRecord(
        run_id="r", attempt=1, started_at=start, ended_at=NOW, outcome=outcome
    )
    assert record.started_at.tzinfo is UTC
    assert RunAttemptRecord.model_validate_json(record.model_dump_json()) == record


@pytest.mark.parametrize(
    "changes",
    [
        {"started_at": NOW.replace(tzinfo=None)},
        {"ended_at": NOW},
        {"outcome": Outcome.RELEASED},
        {"error_code": "failed"},
        {"ended_at": BEFORE, "outcome": Outcome.FINISHED},
        {"attempt": False},
    ],
)
def test_invalid_attempt(changes):
    with pytest.raises(ValidationError):
        RunAttemptRecord(**({"run_id": "r", "attempt": 1, "started_at": NOW} | changes))


def test_control_errors():
    assert issubclass(ExecutionTimeoutError, TimeoutError)
    for exc in (ExecutionTimeoutError, RunCancellationRequested, RunOwnershipLost):
        assert issubclass(exc, RunControlError)
