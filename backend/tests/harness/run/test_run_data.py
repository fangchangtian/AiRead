from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from pydantic import TypeAdapter, ValidationError

from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.run.lifecycle import RunStatus
from ai_read_harness.run.models import RunOptions, RunRecord
from ai_read_harness.run.ownership import ClaimedAttempt, RunOwnership
from ai_read_harness.run.result import (
    RunCancelled,
    RunCompleted,
    RunFailed,
    RunFailure,
    RunResult,
    RunTimedOut,
)

START = datetime(2026, 1, 1, tzinfo=UTC)
SECOND = timedelta(seconds=1)
END = START + 10 * SECOND
FAILURE = RunFailure.workflow_failed()


def record(**changes):
    fields = dict(
        run_id="r",
        workflow=WorkflowIdentity(name="echo", version="1"),
        status=RunStatus.RUNNING,
        last_attempt=1,
        created_at=START - SECOND,
        started_at=START,
        ended_at=None,
        effective_timeout_seconds=10.0,
        deadline_at=END,
        cancel_requested_at=None,
        failure=None,
    )
    return RunRecord(**(fields | changes))


def test_timeout_policy_round_trip():
    assert len({RunOptions(), RunOptions(timeout_seconds=None)}) == 2
    for options in (
        RunOptions(),
        RunOptions(timeout_seconds=None),
        RunOptions(timeout_seconds=3),
    ):
        restored = RunOptions.model_validate_json(options.model_dump_json())
        assert restored.inherits_timeout == options.inherits_timeout
        assert restored.timeout_seconds == options.timeout_seconds
    assert "timeout_seconds" not in RunOptions().model_dump()
    assert not RunOptions(timeout_seconds=None).inherits_timeout


@pytest.mark.parametrize("seconds", [0, -1, True, "3", float("inf"), float("nan")])
def test_invalid_timeout(seconds):
    with pytest.raises(ValidationError):
        RunOptions(timeout_seconds=seconds)


@pytest.mark.parametrize(
    "status", [RunStatus.QUEUED, RunStatus.CANCELLED, RunStatus.FAILED]
)
def test_before_authorization(status):
    r = record(
        status=status,
        last_attempt=0,
        started_at=None,
        deadline_at=None,
        ended_at=START if status.terminal else None,
        failure=FAILURE if status == RunStatus.FAILED else None,
        cancel_requested_at=START if status == RunStatus.CANCELLED else None,
    )
    assert RunRecord.model_validate_json(r.model_dump_json()) == r


def test_authority_deadline_and_cancellation():
    assert record(
        status=RunStatus.CANCELLED, cancel_requested_at=END - SECOND, ended_at=END
    ).status.terminal
    assert record(
        status=RunStatus.TIMED_OUT, cancel_requested_at=END, ended_at=END
    ).status.terminal
    assert record(status=RunStatus.COMPLETED, ended_at=START).status.terminal
    assert (
        record(
            last_attempt=2, effective_timeout_seconds=None, deadline_at=None
        ).started_at
        == START
    )
    assert (
        record(
            started_at=START.astimezone(timezone(8 * timedelta(hours=1)))
        ).started_at.tzinfo
        is UTC
    )
    assert record(effective_timeout_seconds=10.0000009).deadline_at == END


@pytest.mark.parametrize(
    "changes",
    [
        dict(status=RunStatus.QUEUED),
        dict(last_attempt=0),
        dict(last_attempt=True),
        dict(started_at=None),
        dict(created_at=START + SECOND),
        dict(started_at=START.replace(tzinfo=None)),
        dict(deadline_at=None),
        dict(deadline_at=END + SECOND),
        dict(effective_timeout_seconds=None),
        dict(effective_timeout_seconds=1e-9),
        dict(effective_timeout_seconds=1e30),
        dict(failure=FAILURE),
        dict(status=RunStatus.FAILED, ended_at=START),
        dict(ended_at=START),
        dict(status=RunStatus.COMPLETED),
        dict(status=RunStatus.COMPLETED, ended_at=END),
        dict(status=RunStatus.COMPLETED, ended_at=START, cancel_requested_at=START),
        dict(status=RunStatus.TIMED_OUT, ended_at=START),
        dict(status=RunStatus.CANCELLED, ended_at=END, cancel_requested_at=END),
        dict(status=RunStatus.CANCELLED, ended_at=START),
        dict(status=RunStatus.CANCELLED, ended_at=START, cancel_requested_at=END),
    ],
)
def test_invalid_snapshot(changes):
    with pytest.raises(ValidationError):
        record(**changes)


def test_grant_is_private_and_bound_to_one_attempt():
    secret = uuid4()
    for lease in (None, END):
        owner = RunOwnership(
            run_id="r", attempt=1, ownership_id=secret, lease_until=lease
        )
        claim = ClaimedAttempt(
            run=record(), ownership=owner, lease_seconds=10 if lease else None
        )
        assert claim.ownership.ownership_id == secret
        assert str(secret) not in repr(claim) + claim.model_dump_json()
        assert "ownership_id" not in claim.model_dump()["ownership"]
        for run in (
            record(run_id="other"),
            record(last_attempt=2),
            record(cancel_requested_at=START),
            record(status=RunStatus.COMPLETED, ended_at=START),
        ):
            with pytest.raises(ValidationError):
                ClaimedAttempt(
                    run=run, ownership=owner, lease_seconds=10 if lease else None
                )
    with pytest.raises(ValidationError):
        RunOwnership(run_id="r", attempt=1, ownership_id=UUID(int=0), lease_until=None)


def test_typed_outcomes():
    adapter = TypeAdapter(RunResult[int])
    for outcome in (
        RunCompleted[int](run_id="r", output=3),
        RunFailed(run_id="r", failure=FAILURE),
        RunTimedOut(run_id="r"),
        RunCancelled(run_id="r"),
    ):
        assert adapter.validate_json(outcome.model_dump_json()) == outcome
    with pytest.raises(ValidationError):
        adapter.validate_json('{"status":"completed","run_id":"r","output":"3"}')
    with pytest.raises(ValidationError):
        RunCompleted[None](run_id="r")
    assert RunCompleted[None](run_id="r", output=None).output is None
    with pytest.raises(ValidationError):
        RunCancelled(run_id="r", output=None)
    with pytest.raises(ValidationError):
        RunFailure(code="ERROR", message=" ")


def test_process_local_output_keeps_identity():
    class Payload:
        pass

    data = Payload()
    assert RunCompleted[Payload](run_id="r", output=data).output is data
