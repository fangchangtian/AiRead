from datetime import UTC, datetime, timedelta
from inspect import iscoroutinefunction, signature
from typing import get_type_hints
from uuid import uuid4

import pytest
from pydantic import ValidationError

from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.exceptions import StorageError
from ai_read_harness.run.attempt import RunAttemptOutcome
from ai_read_harness.run.exceptions import (
    InvalidRunTransition,
    RunOwnershipLost,
    RunRepositoryUnavailable,
)
from ai_read_harness.run.lifecycle import RunStatus
from ai_read_harness.run.models import RunRecord
from ai_read_harness.run.operations import (
    AcquireRejected,
    AcquireRejectReason,
    OwnershipCheck,
    WorkflowFailed,
    WorkflowSucceeded,
    acquire_rejection,
    resolve_finalization,
    validate_release_outcome,
)
from ai_read_harness.run.ownership import RunOwnership
from ai_read_harness.run.repository import RunRepository
from ai_read_harness.run.result import RunFailure

START = datetime(2026, 1, 1, tzinfo=UTC)
TICK = timedelta(microseconds=1)
END = START + timedelta(seconds=5)
FAILED = WorkflowFailed(failure=RunFailure.workflow_failed())


def running(cancel=None):
    return RunRecord(
        run_id="r",
        workflow=WorkflowIdentity(name="echo", version="1"),
        status=RunStatus.RUNNING,
        last_attempt=2,
        created_at=START,
        started_at=START,
        ended_at=None,
        effective_timeout_seconds=5,
        deadline_at=END,
        cancel_requested_at=cancel,
        failure=None,
    )


def test_repository_surface():
    methods = {name for name in vars(RunRepository) if not name.startswith("_")}
    assert methods == {
        "create",
        "get",
        "acquire",
        "check_ownership",
        "renew",
        "request_cancel",
        "release",
        "finalize",
        "finalize_unowned",
        "list_attempts",
    }
    for name in methods:
        method = getattr(RunRepository, name)
        assert iscoroutinefunction(method)
        assert "return" in get_type_hints(method)
        assert not {"now", "authorized", "status"} & signature(method).parameters.keys()
    assert (
        signature(RunRepository.release).parameters["outcome"].default
        is RunAttemptOutcome.RELEASED
    )
    assert signature(RunRepository.acquire).parameters["lease_seconds"].default is None
    assert issubclass(RunRepositoryUnavailable, StorageError)
    assert not issubclass(RunRepositoryUnavailable, RunOwnershipLost)


@pytest.mark.parametrize(
    "cancel,owned,now,reason",
    [
        (None, False, START, None),
        (None, True, START, AcquireRejectReason.ALREADY_OWNED),
        (START, True, END, AcquireRejectReason.ALREADY_OWNED),
        (START, False, END, AcquireRejectReason.CANCEL_REQUESTED),
        (END, False, END, AcquireRejectReason.DEADLINE_EXPIRED),
        (None, False, END, AcquireRejectReason.DEADLINE_EXPIRED),
    ],
)
def test_acquisition(cancel, owned, now, reason):
    run = running(cancel)
    result = acquire_rejection(run, has_live_owner=owned, now=now)
    if reason is None:
        assert result is None
    else:
        assert result.run == run and result.reason is reason


def test_terminal_record_cannot_be_reopened():
    run = RunRecord(
        **(running().model_dump() | dict(status=RunStatus.COMPLETED, ended_at=START))
    )
    assert (
        acquire_rejection(run, has_live_owner=False, now=END).reason
        is AcquireRejectReason.TERMINAL
    )
    assert (
        resolve_finalization(run, authorized=False, now=END, outcome=FAILED)
        is RunStatus.COMPLETED
    )
    with pytest.raises(ValidationError):
        AcquireRejected(run=running(), reason=AcquireRejectReason.TERMINAL)


@pytest.mark.parametrize("cancel", [None, START])
def test_cleanup_sample_and_lease_boundary(cancel):
    owner = RunOwnership(
        run_id="r", attempt=2, ownership_id=uuid4(), lease_until=END + TICK
    )
    check = OwnershipCheck(run=running(cancel), ownership=owner, authority_now=END)
    assert "ownership_id" not in check.model_dump_json()
    with pytest.raises(ValidationError):
        OwnershipCheck(run=running(cancel), ownership=owner, authority_now=END + TICK)
    with pytest.raises(ValidationError):
        OwnershipCheck(
            run=running(),
            ownership=owner.model_copy(update={"attempt": 1}),
            authority_now=END,
        )


@pytest.mark.parametrize("fact", [WorkflowSucceeded(), FAILED, None])
def test_control_facts_override_outcome(fact):
    assert (
        resolve_finalization(running(START), authorized=True, now=END, outcome=fact)
        is RunStatus.CANCELLED
    )
    assert (
        resolve_finalization(running(END), authorized=True, now=END, outcome=fact)
        is RunStatus.TIMED_OUT
    )
    with pytest.raises(RunOwnershipLost):
        resolve_finalization(running(), authorized=False, now=START, outcome=fact)


def test_missing_fact_is_not_success():
    assert (
        resolve_finalization(
            running(), authorized=True, now=START, outcome=WorkflowSucceeded()
        )
        is RunStatus.COMPLETED
    )
    assert (
        resolve_finalization(running(), authorized=True, now=START, outcome=FAILED)
        is RunStatus.FAILED
    )
    with pytest.raises(InvalidRunTransition):
        resolve_finalization(running(), authorized=True, now=START, outcome=None)
    with pytest.raises(TypeError):
        resolve_finalization(
            running(), authorized=True, now=START, outcome=RunStatus.COMPLETED
        )


@pytest.mark.parametrize("outcome", list(RunAttemptOutcome))
def test_release_reasons(outcome):
    if outcome in (RunAttemptOutcome.OWNERSHIP_LOST, RunAttemptOutcome.FINISHED):
        with pytest.raises(InvalidRunTransition):
            validate_release_outcome(outcome)
    else:
        validate_release_outcome(outcome)
