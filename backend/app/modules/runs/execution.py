import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta

from ai_read_harness.checkpoints.state import (
    AgentState,
    InvalidCheckpoint,
    ToolCall,
    ToolOutcomeUnknown,
    ToolResult,
)
from ai_read_harness.contracts import JSONObject
from ai_read_harness.middleware import (
    Failure,
    MiddlewareEngine,
    MiddlewareRejected,
    RunObservation,
)
from ai_read_harness.models.exceptions import LLMTimeoutError
from ai_read_harness.run.cancellation import run_with_cancellation
from ai_read_harness.run.context import RunContext
from ai_read_harness.run.exceptions import RunCancellationRequested, RunLeaseLost
from ai_read_harness.run.models import RunStatus
from ai_read_harness.runtime.runner import RunRunner
from ai_read_harness.tools import ToolExecutor
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.core.logging import get_logger
from app.modules.runs.repository import AgentRun, RunRepository

logger = get_logger(__name__)


class CheckpointWriteFailed(InvalidCheckpoint):
    code = "RUN_CHECKPOINT_WRITE_FAILED"


class RunExecution:
    """Per-attempt checkpoint handle for a workflow."""

    def __init__(
        self, repository: RunRepository, run: AgentRun, context: RunContext, *,
        middleware: MiddlewareEngine = MiddlewareEngine(),
    ) -> None:
        self.context = context
        self.middleware = middleware
        self._repository = repository
        self._run = run
        self._revision = run.checkpoint_revision
        if not isinstance(run.checkpoint, dict) or type(run.checkpoint.get("version")) is not int:
            raise InvalidCheckpoint("Missing checkpoint version")
        try:
            self._state = AgentState.model_validate(run.checkpoint)
        except ValidationError as error:
            raise InvalidCheckpoint("Incompatible checkpoint") from error

    @property
    def state(self) -> AgentState:
        return self._state.model_copy(deep=True)

    async def ensure_active(self) -> None:
        if await self._repository.cancellation_pending(self._run.id, self._run.attempt):
            raise RunCancellationRequested()

    async def checkpoint(self, step: str, *, context: JSONObject | None = None) -> None:
        await self._save(step=step, context=self._state.context if context is None else context)

    async def prepare_tool(self, call: ToolCall, *, step: str) -> ToolResult | None:
        """Return a saved result, or persist the intent before the caller invokes the tool."""
        for result in self._state.tool_results:
            if result.call.call_id == call.call_id:
                if not result.call.same_intent(call):
                    raise InvalidCheckpoint("Tool call ID is already bound to a different call")
                return result.model_copy(deep=True)
        pending = self._state.pending_tool
        if pending is not None:
            if not pending.same_intent(call):
                raise InvalidCheckpoint("Resolve the pending tool call before starting another")
            if not pending.retry_safe:
                raise ToolOutcomeUnknown("The previous attempt may have invoked this tool", call_id=call.call_id)
        await self._save(step=step, pending_tool=call)
        return None

    async def commit_tool(self, result: ToolResult, *, next_step: str) -> None:
        pending = self._state.pending_tool
        if pending is None or not pending.same_intent(result.call):
            raise InvalidCheckpoint("Tool result does not match the pending call")
        await self._save(
            step=next_step, pending_tool=None,
            tool_results=(*self._state.tool_results, result),
        )

    async def execute_tool(
        self, executor: ToolExecutor, *, call_id: str, name: str, arguments: JSONObject, step: str, next_step: str,
    ) -> ToolResult:
        """Run one tool through the checkpoint for this execution attempt."""
        if executor.context != self.context:
            raise InvalidCheckpoint("Tool view belongs to a different Run context")
        prepared = executor.prepare(call_id=call_id, name=name, arguments=arguments)
        saved = await self.prepare_tool(prepared.call, step=step)
        if saved is not None:
            return saved
        result = await executor.execute(prepared)
        await self.commit_tool(result, next_step=next_step)
        return result

    async def _save(self, **changes) -> None:
        state = AgentState.model_validate(self._state.model_dump() | changes)
        try:
            revision = await self._repository.save_checkpoint(
                self._run.id, self._run.attempt, self._revision, state,
            )
        except SQLAlchemyError as error:
            raise CheckpointWriteFailed() from error
        self._state = state
        self._revision = revision


Execute = Callable[[AgentRun, RunExecution], Awaitable[JSONObject]]


class RunAttemptExecutor:
    """Execute an already claimed Run and commit its outcome."""

    def __init__(
        self, repository: RunRepository, runner: RunRunner, execute: Execute,
        *, timeout_seconds: float, cancel_poll_seconds: float,
        lease: timedelta, heartbeat_seconds: float | None = None,
    ) -> None:
        self._repository = repository
        self._runner = runner
        self._execute = execute
        self._timeout = timeout_seconds
        self._cancel_poll = min(cancel_poll_seconds, heartbeat_seconds) if heartbeat_seconds else cancel_poll_seconds
        self._lease = lease
        self._heartbeat = heartbeat_seconds

    async def run(self, run: AgentRun, *, parent_run_id: str | None = None) -> None:
        status = RunStatus.COMPLETED
        outcome = "completed"
        result = None
        error_code = None
        failure = None
        execution = None
        loop = asyncio.get_running_loop()
        context = RunContext(
            run.thread_id, str(run.id), loop.time() + self._timeout, run.config_version,
            attempt=run.attempt, parent_run_id=parent_run_id,
        )
        heartbeat = self._heartbeat
        next_renewal = loop.time() + heartbeat if heartbeat is not None else None

        async def check_cancellation() -> bool:
            nonlocal next_renewal
            now = loop.time()
            if heartbeat is not None and next_renewal is not None and now >= next_renewal:
                try:
                    pending = await self._repository.renew_lease(run.id, run.attempt, self._lease)
                except SQLAlchemyError as error:
                    logger.warning("run_lease_renewal_failed", run_id=str(run.id), attempt=run.attempt,
                                   error_type=type(error).__name__)
                    raise RunLeaseLost() from error
                next_renewal = now + heartbeat
                return pending
            return await self._repository.cancellation_pending(run.id, run.attempt)

        try:
            async with asyncio.timeout_at(context.deadline):
                execution = RunExecution(self._repository, run, context, middleware=self._runner.engine)
                result = await run_with_cancellation(
                    lambda: self._runner.run(context, lambda: self._execute(run, execution)),
                    check_cancellation,
                    poll_seconds=self._cancel_poll,
                )
                if execution.state.pending_tool is not None:
                    raise ToolOutcomeUnknown("Workflow completed with an unresolved tool call")
        except RunLeaseLost as error:
            outcome, failure = "lease_lost", Failure.from_error(error)
            raise
        except asyncio.CancelledError as error:
            outcome, failure = "cancelled", Failure.from_error(error)
            raise
        except RunCancellationRequested as error:
            outcome, failure = "cancelled", Failure.from_error(error)
            status = RunStatus.CANCELLED
        except TimeoutError as error:
            outcome, failure = "timed_out", Failure(type(error).__name__, "EXECUTION_TIMEOUT")
            status, error_code = RunStatus.TIMED_OUT, "EXECUTION_TIMEOUT"
        except LLMTimeoutError as error:
            outcome, failure = "timed_out", Failure.from_error(error)
            status, error_code = RunStatus.TIMED_OUT, error.code
        except Exception as error:
            error_code = getattr(error, "code", "RUN_EXECUTION_FAILED")
            status = RunStatus.TIMED_OUT if error_code == "READING_TURN_TIMEOUT" else RunStatus.FAILED
            outcome = "rejected" if isinstance(error, MiddlewareRejected) else status.value
            failure = Failure(type(error).__name__, error_code)
            logger.warning("run_execution_failed", run_id=str(run.id), error_code=error_code,
                           error_type=type(error).__name__)
        finally:
            if self._runner.engine.run_finished:
                self._runner.engine.finish_run(RunObservation(
                    context=context, outcome=outcome, result=result if outcome == "completed" else None,
                    usage=None, error=failure,
                ))
        await self._repository.finish(
            run.id, run.attempt, status,
            result=result if status is RunStatus.COMPLETED else None, error_code=error_code,
        )
