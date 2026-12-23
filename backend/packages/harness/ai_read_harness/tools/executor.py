"""Validate and execute a single tool call from a model turn's tool view."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from pydantic import ValidationError

from ai_read_harness._tasks import detach
from ai_read_harness.contracts import JSONObject
from ai_read_harness.exceptions import (
    ExecutionTimeoutError,
    RunControlError,
    ToolError,
    ToolExecutionError,
)
from ai_read_harness.run.context import RunContext
from ai_read_harness.run.deadline import effective_deadline
from ai_read_harness.tools.contracts import ToolCall, ToolResult
from ai_read_harness.tools.exceptions import ToolOutcomeUnknown
from ai_read_harness.run.exceptions import RunRepositoryUnavailable
from ai_read_harness.tools.policies import RetryPolicy, ToolEffect
from ai_read_harness.tools.registry import ToolBinding, ToolView, _valid_timeout


class ToolCallRejected(ToolError):
    """The tool handler was not entered."""

    code = "INVALID_TOOL_CALL"

    def __init__(self, call_id: str, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        self.call_id = call_id
        if reason is not None:
            self.code = reason


class ToolTimedOut(ToolOutcomeUnknown):
    """The tool deadline expired while the outcome was still unknown."""

    code = "TOOL_TIMEOUT"


@dataclass(frozen=True, slots=True)
class PreparedToolCall:
    _view: ToolView
    _binding: ToolBinding
    _call: ToolCall

    @property
    def effect(self) -> ToolEffect:
        return self._binding.effect

    def require_allowed_effect(self) -> None:
        if self.effect not in (ToolEffect.PURE, ToolEffect.READ_ONLY):
            raise ToolCallRejected(
                self._call.call_id, "Tool effect is not permitted", reason="TOOL_EFFECT_DENIED"
            )

    @property
    def retry_policy(self) -> RetryPolicy:
        """Persist the full policy, even when the legacy call only carries retry_safe."""
        policy = self._binding.retry_policy
        assert policy is not None  # Normalized by ToolBinding.__post_init__.
        return policy

    @property
    def call(self) -> ToolCall:
        """Return a detached checkpoint intent."""
        return self._call.model_copy(deep=True)


class ToolExecutor:
    def __init__(self, view: ToolView, *, default_timeout_seconds: float) -> None:
        if not _valid_timeout(default_timeout_seconds):
            raise ValueError("Default tool timeout must be finite and positive")
        self._view = view
        self._default_timeout_seconds = default_timeout_seconds

    @property
    def context(self) -> RunContext:
        return self._view.context

    def prepare(self, *, call_id: str, name: str, arguments: JSONObject) -> PreparedToolCall:
        """Validate the model's call and derive retry policy from the trusted binding."""
        if not isinstance(call_id, str) or not 1 <= len(call_id) <= 128 or any(c.isspace() for c in call_id):
            raise ToolCallRejected(call_id, "Invalid tool call ID")
        if not isinstance(name, str) or not 1 <= len(name) <= 64:
            raise ToolCallRejected(call_id, "Invalid public tool name")
        self._check_run_deadline(call_id)
        if not isinstance(arguments, dict):
            raise ToolCallRejected(call_id, "Tool arguments must be a JSON object")
        try:
            binding = self._view.resolve(name)
            binding.validate_arguments(arguments)
            call = ToolCall.model_validate({
                "call_id": call_id, "name": name, "arguments": arguments, "retry_safe": binding.retry_safe,
            }, strict=True)
        except (ValidationError, RecursionError) as error:
            raise ToolCallRejected(call_id, "Tool arguments must be a JSON object") from error
        except ToolError as error:
            raise ToolCallRejected(call_id, str(error), reason=error.code) from error
        return PreparedToolCall(self._view, binding, call)

    async def execute(
        self, prepared: PreparedToolCall, *, before_dispatch: Callable[[], Awaitable[None]] | None = None
    ) -> ToolResult:
        """Execute after the caller has durably recorded the prepared intent."""
        call = prepared.call
        if prepared._view is not self._view:
            raise ToolCallRejected(call.call_id, "Tool call belongs to a different tool view")
        prepared.require_allowed_effect()
        # Deliver any queued task cancellation before dispatch, even for handlers that do not suspend.
        await asyncio.sleep(0)
        self._check_run_deadline(call.call_id)
        binding = prepared._binding
        loop = asyncio.get_running_loop()
        timer = asyncio.timeout(None)
        error_code = None
        output = None

        async def invoke():
            # Reconfirm ownership in the task that actually enters the handler.
            # Waiting for that check consumes only the Run budget.
            if before_dispatch is not None:
                await before_dispatch()
            self._check_run_deadline(call.call_id)
            deadline = effective_deadline(
                parent_deadline=self.context.deadline,
                timeout_seconds=binding.timeout_seconds or self._default_timeout_seconds,
                now=loop.time(),
            )
            assert deadline is not None
            if loop.time() >= deadline:
                raise ToolCallRejected(call.call_id, "No time left to dispatch")
            timer.reschedule(deadline)
            try:
                return await binding.handler(call.model_copy(deep=True), self.context)
            except (ToolCallRejected, RunRepositoryUnavailable) as error:
                # Once entered, a handler cannot establish pre-dispatch rejection.
                raise ToolOutcomeUnknown(call_id=call.call_id) from error

        try:
            async with timer:
                task = asyncio.create_task(invoke())
                try:
                    output = await asyncio.shield(task)
                finally:
                    if not task.done():
                        task.cancel()
                        detach(task)
                        await asyncio.sleep(0)
                    else:
                        detach(task)
        except (RunControlError, RunRepositoryUnavailable, ToolCallRejected, ToolOutcomeUnknown):
            raise
        except TimeoutError as error:
            self._check_run_deadline(call.call_id)
            raise ToolTimedOut("Tool call timed out", call_id=call.call_id) from error
        except ToolExecutionError as error:
            error_code = error.code
        except Exception as error:
            raise ToolOutcomeUnknown(call_id=call.call_id) from error
        deadline = timer.when()
        assert deadline is not None
        self._check_run_deadline(call.call_id)
        if loop.time() >= deadline:
            raise ToolTimedOut("Tool call timed out", call_id=call.call_id)
        if error_code is None:
            try:
                binding.validate_output(output)
            except (ToolError, RecursionError):
                output, error_code = None, "TOOL_INVALID_OUTPUT"
        return ToolResult(call=call, output=output, error_code=error_code)

    def _check_run_deadline(self, call_id: str) -> None:
        if self.context.deadline is not None and self.context.is_expired(now=asyncio.get_running_loop().time()):
            raise ExecutionTimeoutError(f"Run deadline reached during tool call {call_id!r}")
