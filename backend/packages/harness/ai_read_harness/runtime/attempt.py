"""Coordinate a single authorized Workflow and its monitor."""

import asyncio
from inspect import getattr_static, iscoroutinefunction
from typing import Generic, TypeVar

from ai_read_harness.checkpoints import (
    InvalidCheckpoint,
    RecoveryIncompatible,
    RecoveryResourceMissing,
)
from ai_read_harness.exceptions import (
    CheckpointError,
    ExecutionTimeoutError,
    RunControlError,
)
from ai_read_harness.run.attempt import RunAttemptOutcome
from ai_read_harness.run.exceptions import (
    RunRepositoryUnavailable,
    RunResultUnavailable,
)
from ai_read_harness.run.lifecycle import RunStatus
from ai_read_harness.run.models import RunRecord
from ai_read_harness.run.operations import (
    WorkflowFailed,
    WorkflowOutcome,
    WorkflowSucceeded,
)
from ai_read_harness.run.executor import SavedInput
from ai_read_harness.run.ownership import ClaimedAttempt
from ai_read_harness.run.repository import RunRepository
from ai_read_harness.run.result import (
    RunCancelled,
    RunCompleted,
    RunFailed,
    RunFailure,
    RunResult,
    RunTimedOut,
)
from ai_read_harness.workflows import Workflow, WorkflowInputRepository

from .cancellation import WaitExpired, bounded, drain, remaining
from .config import RuntimeConfig
from .context import _workflow_scope
from .control import AttemptControl, _ExecutionPhase, _OwnershipState
from .monitor import maintain_lease, monitor

InputT = TypeVar("InputT")
OutputT = TypeVar("OutputT")


class _AttemptRuntime(Generic[InputT, OutputT]):
    def __init__(
        self,
        repository: RunRepository,
        attempt: ClaimedAttempt,
        config: RuntimeConfig,
        workflow: Workflow[InputT, OutputT],
        input: InputT | SavedInput,
        *,
        issuer: object,
    ):
        self._issuer = issuer
        self.repository = repository
        self.attempt = attempt
        self.control = AttemptControl(repository, attempt, config)
        self.workflow = workflow
        self.input = input
        self.workflow_started = False
        self.tasks: set[asyncio.Task] = set()
        self.cleanup_end: float | None = None
        self.output: OutputT

    def _stop(self) -> float:
        if self.cleanup_end is None:
            self.cleanup_end = (
                self.control.loop.time() + self.control.config.cleanup_timeout_seconds
            )
            self.control.phase = _ExecutionPhase.STOPPING
            for task in self.tasks:
                if not task.done():
                    task.cancel()
            if (
                self.control.lease_seconds is not None
                and self.control.state is _OwnershipState.ACTIVE
            ):
                self.tasks.add(
                    asyncio.create_task(maintain_lease(self.control, self.cleanup_end))
                )
        return self.cleanup_end

    async def _dispatch(self) -> OutputT:
        control = self.control
        await control.ensure_active()
        assert control.context is not None
        value = self.input
        missing = object()
        declared = getattr_static(self.workflow, "input_codec", missing) is not missing
        saved = None
        if isinstance(self.repository, WorkflowInputRepository):
            saved = await self.repository.load_workflow_input(control.owner)
            control.check_local_active()
        if declared:
            if saved is None:
                raise RecoveryResourceMissing("Missing saved Workflow input")
            try:
                value = saved.restore(
                    run=self.attempt.run,
                    workflow=self.workflow.identity,
                    codec=getattr(self.workflow, "input_codec"),
                )
            except (CheckpointError, RunControlError, RunRepositoryUnavailable):
                raise
            except Exception as exc:
                raise InvalidCheckpoint("Cannot restore Workflow input") from exc
        elif saved is not None:
            raise RecoveryIncompatible("Saved Workflow input requires its codec")
        elif isinstance(value, SavedInput):
            raise RecoveryResourceMissing("Missing saved Workflow input")
        if control.owner.attempt == 1:
            entry = self.workflow.run
        else:
            entry = getattr(self.workflow, "resume", None)
            if not iscoroutinefunction(entry):
                raise RecoveryIncompatible("Successor requires explicit async resume")
        control.check_local_active()
        with _workflow_scope(self._issuer, control, input_restored=declared) as context:
            self.workflow_started = True
            return await entry(value, context=context)

    async def _drive(self) -> WorkflowOutcome:
        c = self.control
        await c.ensure_active()
        self.attempt.run.workflow.require_compatible(self.workflow.identity)
        assert c.context is not None
        c.phase = _ExecutionPhase.EXECUTING
        watch = asyncio.create_task(monitor(c))
        work = asyncio.create_task(self._dispatch())
        self.tasks.update((watch, work))
        done, _ = await asyncio.wait(
            {*self.tasks, c.stopped},
            timeout=c.context.remaining_seconds(now=c.loop.time()),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if c.stop is not None:
            raise c.stop
        if not done or c.context.is_expired(now=c.loop.time()):
            raise ExecutionTimeoutError()
        if watch in done:
            watch.result()
        try:
            self.output = work.result()
        except (RunControlError, RunRepositoryUnavailable):
            raise
        except Exception:
            # Admission/restore errors precede Workflow.run and cannot be its outcome.
            if not self.workflow_started:
                raise
            fact = WorkflowFailed(failure=RunFailure.workflow_failed())
        else:
            fact = WorkflowSucceeded()
        # A concurrent monitor may be reconfirming authority. Do not publish yet.
        await c.ensure_active()
        return fact

    async def _commit(self, fact: WorkflowOutcome, deadline: float) -> RunRecord:
        owner = self.control.owner
        check_first = False
        write_timed_out = False
        while remaining(deadline):
            try:
                if check_first:
                    record = await bounded(self.repository.get(owner.run_id), deadline)
                    if record.status.terminal:
                        if record.status is RunStatus.COMPLETED:
                            history = await bounded(
                                self.repository.list_attempts(owner.run_id), deadline
                            )
                            if (
                                record.last_attempt != owner.attempt
                                or not history
                                or history[-1].attempt != owner.attempt
                                or history[-1].outcome is not RunAttemptOutcome.FINISHED
                            ):
                                raise RunResultUnavailable(owner.run_id)
                        return record
                    if write_timed_out:
                        # A slow adapter may still be committing. Never submit concurrently.
                        raise WaitExpired()
                    await bounded(self.repository.check_ownership(owner), deadline)
                # Reserve part of the shared budget for an authoritative read-back.
                write_end = deadline - min(0.1, remaining(deadline) / 4)
                try:
                    return await bounded(
                        self.repository.finalize(owner, outcome=fact), write_end
                    )
                except WaitExpired:
                    write_timed_out = True
                    check_first = True
            except RunRepositoryUnavailable:
                if check_first:
                    await asyncio.sleep(min(0.02, remaining(deadline)))
                check_first = True
        raise RunRepositoryUnavailable("Unconfirmed terminal write")

    async def _finish(self, fact: WorkflowOutcome) -> RunResult[OutputT]:
        deadline = self._stop()
        try:
            record = await self._commit(fact, deadline)
        except WaitExpired as exc:
            raise RunRepositoryUnavailable("Terminal confirmation timed out") from exc
        if record.status is RunStatus.CANCELLED:
            return RunCancelled(run_id=record.run_id)
        if record.status is RunStatus.TIMED_OUT:
            return RunTimedOut(run_id=record.run_id)
        if record.status is RunStatus.FAILED and record.failure is not None:
            return RunFailed(run_id=record.run_id, failure=record.failure)
        if record.status is RunStatus.COMPLETED and isinstance(fact, WorkflowSucceeded):
            return RunCompleted(run_id=record.run_id, output=self.output)
        raise RunResultUnavailable(record.run_id)

    async def _release(
        self, outcome: RunAttemptOutcome, code: str | None = None
    ) -> None:
        deadline = self._stop()
        if self.control.state is _OwnershipState.LOST:
            return
        try:
            await bounded(
                self.repository.release(
                    self.control.owner, outcome=outcome, error_code=code
                ),
                deadline,
            )
        except Exception:
            # Best effort only. Preserve the original control or host exception.
            pass

    async def _controlled_stop(self, error: RunControlError) -> RunResult[OutputT]:
        if self.control.state is _OwnershipState.LOST:
            raise error
        deadline = self._stop()
        try:
            sample = await bounded(
                self.repository.check_ownership(self.control.owner), deadline
            )
        except WaitExpired as exc:
            raise RunRepositoryUnavailable("Cannot verify stop request") from exc
        run = sample.run
        if run.cancel_requested_at is not None or (
            run.deadline_at and sample.authority_now >= run.deadline_at
        ):
            return await self._finish(None)
        # A Workflow exception or an early local timer cannot invent an authoritative stop.
        await self._release(RunAttemptOutcome.EXECUTION_FAILED, error.code)
        raise error

    async def run(self) -> RunResult[OutputT]:
        try:
            try:
                fact = await self._drive()
            except CheckpointError as error:
                code = error.code
                if (
                    isinstance(error, RecoveryIncompatible)
                    and self.control.phase is _ExecutionPhase.PREPARING
                ):
                    code = "WORKFLOW_IDENTITY_MISMATCH"
                await self._release(RunAttemptOutcome.EXECUTION_FAILED, code)
                raise
            except RunControlError as error:
                return await self._controlled_stop(error)
            except RunRepositoryUnavailable:
                raise
            except Exception:
                await self._release(
                    RunAttemptOutcome.EXECUTION_FAILED, "ATTEMPT_INITIALIZATION_FAILED"
                )
                raise
            return await self._finish(fact)
        except asyncio.CancelledError:
            await self._release(RunAttemptOutcome.TERMINATED)
            raise
        finally:
            deadline = self._stop()
            self.control.phase = _ExecutionPhase.CLOSED
            await drain(self.tasks, deadline)
