"""Shared decisions on a locked snapshot. Adapters publish only on clean exit."""

from abc import ABC, abstractmethod
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from datetime import datetime
from uuid import uuid4

from pydantic import TypeAdapter

from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.contracts import Identifier
from ai_read_harness.exceptions import ExecutionTimeoutError
from ai_read_harness.run.attempt import RunAttemptOutcome, RunAttemptRecord
from ai_read_harness.run.exceptions import (
    InvalidRunTransition,
    RunCancellationRequested,
    RunOwnershipLost,
)
from ai_read_harness.run.lifecycle import RunStatus, resolve_run_status
from ai_read_harness.run.models import (
    RunDispatchMode,
    RunRecord,
    TimeoutSeconds,
    run_deadline_at,
)
from ai_read_harness.run.operations import (
    AcquireResult,
    OwnershipCheck,
    WorkflowFailed,
    WorkflowOutcome,
    WorkflowSucceeded,
    acquire_rejection,
    resolve_finalization,
    validate_release_outcome,
)
from ai_read_harness.run.ownership import ClaimedAttempt, RunOwnership
from ai_read_harness.run.result import RunFailure
from ai_read_harness.workflows.inputs import EncodedWorkflowInput
from ai_read_harness.workflows.outputs import WorkflowOutputSnapshot

_DURATION = TypeAdapter(TimeoutSeconds)


def _lease_end(now: datetime, seconds: float) -> datetime:
    return run_deadline_at(now, _DURATION.validate_python(seconds, strict=True))


def _updated(record: RunRecord, **changes: object) -> RunRecord:
    # model_copy(update=...) skips lifecycle validation.
    return RunRecord.model_validate(record.model_dump() | changes)


@dataclass(frozen=True, slots=True)
class _StoredRun:
    record: RunRecord
    ownership: RunOwnership | None = None
    attempts: tuple[RunAttemptRecord, ...] = ()
    retired: bool = False
    output_snapshot: str | None = None

    def live(self, now: datetime) -> bool:
        owner = self.ownership
        return (
            not self.retired
            and owner is not None
            and (owner.lease_until is None or now < owner.lease_until)
        )

    def require_owner(self, supplied: RunOwnership, now: datetime) -> RunOwnership:
        owner = self.ownership
        if (
            owner is None
            or not self.live(now)
            or owner.run_id != supplied.run_id
            or owner.attempt != supplied.attempt
            or owner.ownership_id != supplied.ownership_id
        ):
            raise RunOwnershipLost()
        return owner

    def close(
        self,
        now: datetime,
        outcome: RunAttemptOutcome,
        error_code: Identifier | None = None,
    ) -> "_StoredRun":
        last = self.attempts[-1]
        ended = RunAttemptRecord(
            run_id=last.run_id,
            attempt=last.attempt,
            worker_id=last.worker_id,
            started_at=last.started_at,
            ended_at=now,
            outcome=outcome,
            error_code=error_code,
        )
        return replace(
            self, ownership=None, retired=False, attempts=(*self.attempts[:-1], ended)
        )

    def expire(self, now: datetime) -> "_StoredRun":
        if self.ownership is not None and not self.live(now):
            return self.close(now, RunAttemptOutcome.OWNERSHIP_LOST)
        return self


def _finish(state: _StoredRun, now: datetime, outcome: WorkflowOutcome) -> _StoredRun:
    """Caller has fenced the current owner or established unowned management authority."""
    status = resolve_finalization(
        state.record, authorized=True, now=now, outcome=outcome
    )
    failure = (
        outcome.failure
        if status is RunStatus.FAILED and isinstance(outcome, WorkflowFailed)
        else None
    )
    record = _updated(state.record, status=status, ended_at=now, failure=failure)
    if state.ownership is not None:
        state = state.close(
            now, RunAttemptOutcome.FINISHED, failure.code if failure else None
        )
    snapshot = None
    if status is RunStatus.COMPLETED and isinstance(outcome, WorkflowSucceeded):
        snapshot = outcome.output_snapshot
        if (snapshot is None) != (record.output_codec_version is None):
            raise InvalidRunTransition("Missing or unexpected Workflow output")
        if snapshot is not None:
            WorkflowOutputSnapshot.read(snapshot, run_id=record.run_id).verify(record)
    return replace(state, record=record, output_snapshot=snapshot)


@dataclass(slots=True)
class _Change:
    state: _StoredRun
    now: datetime

    def publish(self, state: _StoredRun) -> RunRecord:
        self.state = state
        return state.record


class _RunOperations(ABC):
    async def create(
        self,
        *,
        run_id: Identifier,
        workflow: WorkflowIdentity,
        effective_timeout_seconds: float | None,
    ) -> RunRecord:
        return await self._create(
            run_id=run_id,
            workflow=workflow,
            effective_timeout_seconds=effective_timeout_seconds,
            encoded=None,
        )

    async def create_with_input(
        self,
        *,
        run_id: Identifier,
        workflow: WorkflowIdentity,
        effective_timeout_seconds: float | None,
        encoded: EncodedWorkflowInput,
    ) -> RunRecord:
        detached = EncodedWorkflowInput.model_validate(encoded.model_dump())
        return await self._create(
            run_id=run_id,
            workflow=workflow,
            effective_timeout_seconds=effective_timeout_seconds,
            encoded=detached,
        )

    async def create_dispatch(
        self,
        *,
        run_id: Identifier,
        workflow: WorkflowIdentity,
        effective_timeout_seconds: float | None,
        encoded: EncodedWorkflowInput | None,
        dispatch_mode: RunDispatchMode,
        output_codec_version: Identifier,
        cancelled: bool = False,
    ) -> RunRecord:
        if dispatch_mode is RunDispatchMode.SCHEDULED and encoded is None:
            raise InvalidRunTransition("Scheduled Runs require saved input")
        return await self._create(
            run_id=run_id,
            workflow=workflow,
            effective_timeout_seconds=effective_timeout_seconds,
            encoded=encoded,
            dispatch_mode=dispatch_mode,
            output_codec_version=output_codec_version,
            cancelled=cancelled,
        )

    async def settle_scheduled(self, run_id: Identifier) -> bool:
        """Resolve only already-effective cancellation/expiry without a live owner."""
        async with self._operation(run_id) as change:
            state = change.state.expire(change.now)
            run = state.record
            if (
                run.dispatch_mode is not RunDispatchMode.SCHEDULED
                or run.status.terminal
                or state.ownership is not None
            ):
                return False
            if run.cancel_requested_at is None and (
                run.deadline_at is None or run.deadline_at > change.now
            ):
                return False
            change.publish(_finish(state, change.now, None))
            return True

    @abstractmethod
    async def _create(
        self,
        *,
        run_id: Identifier,
        workflow: WorkflowIdentity,
        effective_timeout_seconds: float | None,
        encoded: EncodedWorkflowInput | None,
        dispatch_mode: RunDispatchMode = RunDispatchMode.DIRECT,
        output_codec_version: Identifier | None = None,
        cancelled: bool = False,
    ) -> RunRecord: ...

    _default_lease_seconds: float | None = None

    @abstractmethod
    def _operation(
        self, run_id: Identifier
    ) -> AbstractAsyncContextManager[_Change]: ...

    @abstractmethod
    def _can_manage(self) -> bool: ...

    async def acquire(
        self,
        *,
        run_id: Identifier,
        worker_id: Identifier | None = None,
        lease_seconds: float | None = None,
    ) -> AcquireResult:
        async with self._operation(run_id) as change:
            state = change.state
            now = change.now
            state = state.expire(now)
            run = state.record
            rejection = acquire_rejection(
                run, has_live_owner=state.ownership is not None, now=now
            )
            if rejection is not None:
                change.publish(state)
                return rejection
            if lease_seconds is None:
                lease_seconds = self._default_lease_seconds
            attempt = run.last_attempt + 1
            deadline = run.deadline_at
            if run.started_at is None and run.effective_timeout_seconds is not None:
                deadline = run_deadline_at(now, run.effective_timeout_seconds)
            record = _updated(
                run,
                status=RunStatus.RUNNING,
                last_attempt=attempt,
                started_at=run.started_at or now,
                deadline_at=deadline,
            )
            owner = RunOwnership(
                run_id=run_id,
                attempt=attempt,
                ownership_id=uuid4(),
                lease_until=None
                if lease_seconds is None
                else _lease_end(now, lease_seconds),
            )
            history = RunAttemptRecord(
                run_id=run_id, attempt=attempt, started_at=now, worker_id=worker_id
            )
            claim = ClaimedAttempt(
                run=record, ownership=owner, lease_seconds=lease_seconds
            )
            change.publish(_StoredRun(record, owner, (*state.attempts, history)))
            return claim

    async def check_ownership(self, ownership: RunOwnership) -> OwnershipCheck:
        async with self._operation(ownership.run_id) as change:
            state = change.state
            now = change.now
            owner = state.require_owner(ownership, now)
            return OwnershipCheck(run=state.record, ownership=owner, authority_now=now)

    async def renew(
        self, ownership: RunOwnership, *, lease_seconds: float
    ) -> RunOwnership:
        async with self._operation(ownership.run_id) as change:
            state = change.state
            now = change.now
            owner = state.require_owner(ownership, now)
            if owner.lease_until is None:
                raise InvalidRunTransition("Cannot renew an unleased grant")
            renewed = RunOwnership(
                run_id=owner.run_id,
                attempt=owner.attempt,
                ownership_id=owner.ownership_id,
                lease_until=max(owner.lease_until, _lease_end(now, lease_seconds)),
            )
            change.publish(replace(state, ownership=renewed))
            return renewed

    async def request_cancel(self, run_id: Identifier) -> RunRecord:
        async with self._operation(run_id) as change:
            state = change.state
            if state.record.status.terminal:
                return state.record
            now = change.now
            state = state.expire(now)
            if state.record.cancel_requested_at is None:
                state = replace(
                    state, record=_updated(state.record, cancel_requested_at=now)
                )
            if state.ownership is None:
                state = _finish(state, now, None)
            return change.publish(state)

    async def release(
        self,
        ownership: RunOwnership,
        *,
        outcome: RunAttemptOutcome = RunAttemptOutcome.RELEASED,
        error_code: Identifier | None = None,
    ) -> RunRecord:
        async with self._operation(ownership.run_id) as change:
            state = change.state
            now = change.now
            state.require_owner(ownership, now)
            validate_release_outcome(outcome)
            run = state.record
            status = resolve_run_status(
                run.status,
                authorized=True,
                now=now,
                deadline_at=run.deadline_at,
                cancel_requested_at=run.cancel_requested_at,
            )
            if status.terminal:
                return change.publish(_finish(state, now, None))
            return change.publish(state.close(now, outcome, error_code))

    async def finalize(
        self, ownership: RunOwnership, *, outcome: WorkflowOutcome
    ) -> RunRecord:
        async with self._operation(ownership.run_id) as change:
            state = change.state
            now = change.now
            state.require_owner(ownership, now)
            return change.publish(_finish(state, now, outcome))

    async def finalize_unowned(
        self, run_id: Identifier, *, failure: RunFailure | None = None
    ) -> RunRecord:
        if not self._can_manage():
            raise PermissionError(
                "Unowned finalization requires a host management handle"
            )
        async with self._operation(run_id) as change:
            state = change.state
            if state.record.status.terminal:
                return state.record
            now = change.now
            state = state.expire(now)
            if state.ownership is not None:
                raise InvalidRunTransition("Run still has a live owner")
            fact = WorkflowFailed(failure=failure) if failure is not None else None
            return change.publish(_finish(state, now, fact))


def authorize(state: _StoredRun, owner: RunOwnership, now: datetime) -> None:
    state.require_owner(owner, now)
    run = state.record
    status = resolve_run_status(
        run.status,
        authorized=True,
        now=now,
        deadline_at=run.deadline_at,
        cancel_requested_at=run.cancel_requested_at,
    )
    if status is RunStatus.CANCELLED:
        raise RunCancellationRequested()
    if status is RunStatus.TIMED_OUT:
        raise ExecutionTimeoutError()
    if status is not RunStatus.RUNNING:
        raise RunOwnershipLost()
