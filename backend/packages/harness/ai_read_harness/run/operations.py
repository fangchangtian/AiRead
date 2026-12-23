"""Repository operation results and pure checks on atomically observed facts."""

from datetime import datetime
from enum import StrEnum
from typing import Self, TypeAlias

from pydantic import ConfigDict, model_validator

from ai_read_harness.contracts import Contract

from .attempt import RunAttemptOutcome
from .exceptions import InvalidRunTransition
from .lifecycle import RunStatus, resolve_run_status
from .models import RunRecord, UTCTime
from .ownership import ClaimedAttempt, RunOwnership
from .result import RunFailure


class AcquireRejectReason(StrEnum):
    TERMINAL = "terminal"
    ALREADY_OWNED = "already_owned"
    CANCEL_REQUESTED = "cancel_requested"
    DEADLINE_EXPIRED = "deadline_expired"


class AcquireRejected(Contract):
    run: RunRecord
    reason: AcquireRejectReason

    @model_validator(mode="after")
    def validate_facts(self) -> Self:
        run = self.run
        if run.status.terminal != (self.reason is AcquireRejectReason.TERMINAL):
            raise ValueError("Terminal rejection must match the recorded status")
        if (
            self.reason is AcquireRejectReason.ALREADY_OWNED
            and run.status is not RunStatus.RUNNING
        ):
            raise ValueError("Only a running Run can have a live owner")
        cancel, deadline = run.cancel_requested_at, run.deadline_at
        if self.reason is AcquireRejectReason.CANCEL_REQUESTED:
            if cancel is None or (deadline is not None and cancel >= deadline):
                raise ValueError("Missing effective cancellation")
        if self.reason is AcquireRejectReason.DEADLINE_EXPIRED:
            if deadline is None or (cancel is not None and cancel < deadline):
                raise ValueError("Missing deadline or cancellation takes precedence")
        return self


AcquireResult: TypeAlias = ClaimedAttempt | AcquireRejected


class OwnershipCheck(Contract):
    """Live authority sample, including cancellation or deadline during cleanup."""

    model_config = ConfigDict(hide_input_in_errors=True)
    run: RunRecord
    ownership: RunOwnership
    authority_now: UTCTime

    @model_validator(mode="after")
    def validate_sample(self) -> Self:
        run, owner = self.run, self.ownership
        if run.status is not RunStatus.RUNNING or run.started_at is None:
            raise ValueError("Ownership requires a running Run")
        if (run.run_id, run.last_attempt) != (owner.run_id, owner.attempt):
            raise ValueError("Ownership does not match the current attempt")
        if self.authority_now < (run.cancel_requested_at or run.started_at):
            raise ValueError("Authority time predates observed Run facts")
        if owner.lease_until is not None and self.authority_now >= owner.lease_until:
            raise ValueError("Ownership sample contains an expired lease")
        return self


class WorkflowSucceeded(Contract):
    """Workflow returned, including an explicit None output."""

    output_snapshot: str | None = None


class WorkflowFailed(Contract):
    failure: RunFailure


WorkflowOutcome: TypeAlias = WorkflowSucceeded | WorkflowFailed | None


def validate_release_outcome(outcome: RunAttemptOutcome) -> None:
    if not isinstance(outcome, RunAttemptOutcome) or outcome not in (
        RunAttemptOutcome.RELEASED,
        RunAttemptOutcome.EXECUTION_FAILED,
        RunAttemptOutcome.TERMINATED,
    ):
        raise InvalidRunTransition(
            "Only the authority can confirm completion or ownership loss"
        )


def acquire_rejection(
    run: RunRecord, *, has_live_owner: bool, now: datetime
) -> AcquireRejected | None:
    """Use inside acquisition after checking the latest grant against authority time."""
    if run.status.terminal:
        reason = AcquireRejectReason.TERMINAL
    elif has_live_owner:
        reason = AcquireRejectReason.ALREADY_OWNED
    else:
        status = resolve_run_status(
            run.status,
            authorized=True,
            now=now,
            deadline_at=run.deadline_at,
            cancel_requested_at=run.cancel_requested_at,
        )
        if status is RunStatus.CANCELLED:
            reason = AcquireRejectReason.CANCEL_REQUESTED
        elif status is RunStatus.TIMED_OUT:
            reason = AcquireRejectReason.DEADLINE_EXPIRED
        else:
            return None
    return AcquireRejected(run=run, reason=reason)


def resolve_finalization(
    run: RunRecord, *, authorized: bool, now: datetime, outcome: WorkflowOutcome
) -> RunStatus:
    """Translate Workflow facts after the repository establishes authority."""
    if outcome is not None and not isinstance(
        outcome, (WorkflowSucceeded, WorkflowFailed)
    ):
        raise TypeError("Expected a Workflow fact or None")
    status = resolve_run_status(
        run.status,
        authorized=authorized,
        now=now,
        deadline_at=run.deadline_at,
        cancel_requested_at=run.cancel_requested_at,
        completed=isinstance(outcome, WorkflowSucceeded),
        failed=isinstance(outcome, WorkflowFailed),
    )
    if not status.terminal:
        raise InvalidRunTransition("No terminal fact available")
    return status
