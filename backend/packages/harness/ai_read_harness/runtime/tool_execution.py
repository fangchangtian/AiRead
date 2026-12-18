"""Coordinate one logical tool call. Only an atomic claim authorizes dispatch."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Never

from ai_read_harness.agent.execution import ToolExecutionRequest
from ai_read_harness.contracts import same_contracts
from ai_read_harness.exceptions import (
    ExecutionTimeoutError,
    RunControlError,
    StorageError,
)
from ai_read_harness.tools import (
    PreparedToolCall,
    ToolAttemptOutcome,
    ToolAttemptStatus as Attempt,
    ToolCallCancelled,
    ToolCallRejected,
    ToolChangeNotifier,
    ToolEffect,
    ToolExecution,
    ToolExecutionConflict,
    ToolExecutionIntent,
    ToolExecutionRepository,
    ToolExecutionStatus as Status,
    ToolExecutor,
    ToolOutcomeUnknown,
    ToolResult,
    ToolTimedOut,
)
from ai_read_harness.tools.exceptions import (
    ToolClaimUnconfirmed,
    ToolSettlementUnconfirmed,
)

from .cancellation import bounded, detach, WaitExpired
from .context import _Dispatch

_SETTLED = (Status.SUCCEEDED, Status.FAILED)
_ALLOWED_EFFECTS = (ToolEffect.PURE, ToolEffect.READ_ONLY)


async def execute_tool(
    dispatch: _Dispatch,
    executor: ToolExecutor,
    request: ToolExecutionRequest,
    *,
    repository: ToolExecutionRepository | None,
    allowed_tools: frozenset[str],
    limit: int,
) -> ToolResult:
    control = dispatch.require_current()
    context = dispatch.context.run_context
    call_id = request.call_id(context.run_id)
    if repository is None:
        raise ToolCallRejected(call_id, "Tool storage is unavailable")
    if executor.context is not context or request.name not in allowed_tools:
        raise ToolCallRejected(call_id, "Tool is not authorized for this attempt")
    prepared = executor.prepare(
        call_id=call_id, name=request.name, arguments=request.arguments
    )
    if prepared.effect not in _ALLOWED_EFFECTS:
        raise ToolCallRejected(
            call_id, "Tool effect is not permitted", reason="TOOL_EFFECT_DENIED"
        )
    call = prepared.call
    intent = ToolExecutionIntent(
        run_id=context.run_id,
        call_id=call_id,
        step=request.step,
        index=request.index,
        decision_id=request.decision_id,
        tool_name=call.name,
        arguments=call.arguments,
        idempotency_key=call_id,
        retry_policy=prepared.retry_policy,
    )
    operation = _ToolOperation(dispatch, repository, limit, intent)
    task = asyncio.create_task(operation.run(executor, prepared))
    try:
        await asyncio.wait(
            {task, control.stopped, dispatch.closed},
            timeout=context.remaining_seconds(now=control.loop.time()),
            return_when=asyncio.FIRST_COMPLETED,
        )
        dispatch.require_current()._business_allowed()
        if not task.done():
            raise ExecutionTimeoutError()
        return task.result()
    finally:
        if not task.done():
            task.cancel()
        detach(task)


@dataclass(frozen=True, slots=True)
class _ToolOperation:
    dispatch: _Dispatch
    repo: ToolExecutionRepository
    limit: int
    intent: ToolExecutionIntent

    def _check(self) -> None:
        self.dispatch.require_current().check_local_active()

    async def _active(self) -> None:
        await self.dispatch.require_current().ensure_active()
        self._check()

    async def _wait(self, version: int | None) -> None:
        control = self.dispatch.require_current()
        delay = control.config.control_poll_seconds
        if version is not None and isinstance(self.repo, ToolChangeNotifier):
            try:
                await bounded(
                    self.repo.wait_for_tool_change(after=version),
                    control.loop.time() + delay,
                )
                return
            except WaitExpired:
                return
            except RunControlError:
                raise
            except (StorageError, TimeoutError, ConnectionError):
                pass
        await asyncio.sleep(delay)

    async def _capacity(self) -> bool:
        """Return True to reread immediately, False to wait for a running sibling."""
        current_attempt = self.dispatch.context.run_context.attempt
        pending = await self.repo.list_unresolved()
        for item in pending:
            if (
                item.record.status is Status.RUNNING
                and item.latest is not None
                and item.latest.run_attempt < current_attempt
            ):
                try:
                    await self.repo.mark_lost(item)
                except ToolExecutionConflict:
                    if await self.repo.get(item.record.call_id) == item:
                        raise
                return True
        unknown = [item for item in pending if item.record.status is Status.UNKNOWN]
        if len(unknown) < self.limit:
            return False
        for item in unknown:
            try:
                await self.repo.reconcile(item)
                return True
            except ToolOutcomeUnknown:
                continue
            except ToolExecutionConflict:
                if await self.repo.get(item.record.call_id) == item:
                    raise
                return True
        raise ToolOutcomeUnknown(
            "All tool slots require verification", call_id=self.intent.call_id
        )

    async def run(
        self, executor: ToolExecutor, prepared: PreparedToolCall
    ) -> ToolResult:
        self._check()
        registered = await self.repo.register(self.intent)
        while True:
            await self._active()
            version = None
            if isinstance(self.repo, ToolChangeNotifier):
                try:
                    version = await self.repo.tool_version()
                except RunControlError:
                    raise
                except (StorageError, TimeoutError, ConnectionError):
                    pass
            current = await self.repo.get(self.intent.call_id)
            if (
                current is None
                or current.record.execution_id != registered.record.execution_id
                or not registered.record.same_intent(current.record)
            ):
                raise ToolExecutionConflict("Tool identity changed after registration")
            state = current.record.status
            if state in _SETTLED:
                return current.record.to_tool_result()
            if state is Status.CANCELLED:
                raise ToolCallCancelled(self.intent.call_id)
            active = None
            try:
                if state is Status.UNKNOWN:
                    await self.repo.reconcile(current)
                    continue
                if state is Status.RUNNING:
                    assert current.latest is not None
                    if (
                        current.latest.run_attempt
                        < self.dispatch.context.run_context.attempt
                    ):
                        await self.repo.mark_lost(current)
                        continue
                else:
                    active = await self._claim(current)
                    if active is None and await self._capacity():
                        continue
            except ToolExecutionConflict:
                # Another waiter won the compare-and-set. Never retry a real intent conflict.
                if await self.repo.get(self.intent.call_id) == current:
                    raise
                continue
            if active is not None:
                return await self._invoke(active, executor, prepared)
            await self._wait(version)

    async def _claim(self, current: ToolExecution) -> ToolExecution | None:
        # A commit can succeed without returning the grant. Another waiter may
        # also have won, so a read-back of RUNNING cannot authorize dispatch.
        control = self.dispatch.require_current()
        try:
            return await self.repo.claim(current)
        except RunControlError:
            raise
        except (
            StorageError,
            TimeoutError,
            ConnectionError,
            asyncio.CancelledError,
        ) as error:
            if not isinstance(error, asyncio.CancelledError):
                try:
                    saved = await bounded(
                        self.repo.get(current.record.call_id),
                        control.loop.time() + control.config.cleanup_timeout_seconds,
                    )
                except RunControlError:
                    raise
                except (StorageError, TimeoutError, ConnectionError, WaitExpired):
                    saved = None
                if saved is not None and saved.record.status in _SETTLED:
                    # The outer loop verifies the full intent before reusing it.
                    raise ToolExecutionConflict("Call already settled") from error
            failure = ToolClaimUnconfirmed(self.intent.call_id)
            failure.__cause__ = error
            if not self.dispatch.closed.done():
                control.signal(failure)
            if isinstance(error, asyncio.CancelledError):
                raise
            raise failure

    async def _settle(
        self, active: ToolExecution, outcome: ToolAttemptOutcome
    ) -> ToolExecution:
        await self._active()
        try:
            return await self.repo.settle(active, outcome)
        except RunControlError:
            raise
        except (StorageError, TimeoutError, ConnectionError) as error:
            # A lost reply does not imply a failed commit. Never re-dispatch.
            try:
                saved = await self.repo.get(self.intent.call_id)
            except RunControlError:
                raise
            except (StorageError, TimeoutError, ConnectionError) as read_error:
                self._unconfirmed(read_error)
            if (
                saved is None
                or saved.latest is None
                or active.latest is None
                or saved.latest.finished_at is None
            ):
                self._unconfirmed(error)
            # Reconstruct the exact commit using the authoritative timestamp.
            # Ordinary equality treats JSON false and 0 as interchangeable.
            expected = active.settle(
                attempt_id=active.latest.attempt_id,
                run_attempt=active.latest.run_attempt,
                at=saved.latest.finished_at,
                **outcome.model_dump(),
            )
            if not same_contracts([expected], [saved]):
                self._unconfirmed(error)
            return saved

    def _unconfirmed(self, cause: Exception) -> Never:
        # A RUNNING record now has no local producer. Wake every waiter, including
        # those on unlimited Runs, and leave the claim for a fenced successor.
        failure = ToolSettlementUnconfirmed(self.intent.call_id)
        failure.__cause__ = cause
        self.dispatch.require_current().signal(failure)
        raise failure

    async def _cancel_claim(self, active: ToolExecution, entered: bool) -> None:
        # Cancellation may interrupt the reply after a successful atomic commit.
        # Do not overwrite that result or stop the Attempt on a stale comparison.
        saved = await self.repo.get(self.intent.call_id)
        if saved is None or not active.record.same_intent(saved.record):
            raise ToolExecutionConflict("Missing or changed cancelled tool claim")
        if not same_contracts([active], [saved]):
            if saved.record.execution_id != active.record.execution_id:
                raise ToolExecutionConflict("Replaced tool execution")
            return
        status = Attempt.UNKNOWN if entered else Attempt.CANCELLED
        await self._settle(active, ToolAttemptOutcome(status=status))

    async def _invoke(
        self, active: ToolExecution, executor: ToolExecutor, prepared: PreparedToolCall
    ) -> ToolResult:
        entered = False

        async def before_dispatch() -> None:
            nonlocal entered
            await self._active()
            entered = True

        try:
            return await self._execute_and_settle(
                active, executor, prepared, before_dispatch
            )
        except asyncio.CancelledError:
            # A caller may cancel only this operation while its Run stays active.
            # A revoked owner must leave recovery to its successor.
            try:
                control = self.dispatch.require_current()
                control._business_allowed()
                await bounded(
                    self._cancel_claim(active, entered),
                    control.loop.time() + control.config.cleanup_timeout_seconds,
                )
            except RunControlError:
                # The existing stop reason takes precedence.
                pass
            except Exception as error:
                if control.stop is None and not self.dispatch.closed.done():
                    failure = ToolSettlementUnconfirmed(self.intent.call_id)
                    failure.__cause__ = error
                    control.signal(failure)
            raise

    async def _execute_and_settle(
        self,
        active: ToolExecution,
        executor: ToolExecutor,
        prepared: PreparedToolCall,
        before_dispatch: Callable[[], Awaitable[None]],
    ) -> ToolResult:
        try:
            result = await executor.execute(prepared, before_dispatch=before_dispatch)
        except ToolCallRejected:
            await self._settle(active, ToolAttemptOutcome(status=Attempt.CANCELLED))
            raise
        except ToolOutcomeUnknown as error:
            status = (
                Attempt.TIMED_OUT
                if isinstance(error, ToolTimedOut)
                else Attempt.UNKNOWN
            )
            await self._settle(
                active, ToolAttemptOutcome(status=status, error_code=error.code)
            )
            raise
        outcome = ToolAttemptOutcome(
            status=Attempt.SUCCEEDED if result.error_code is None else Attempt.FAILED,
            result=result.output,
            error_code=result.error_code,
        )
        saved = await self._settle(active, outcome)
        return saved.record.to_tool_result()
