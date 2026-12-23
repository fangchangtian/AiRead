"""Attempt-scoped execution port. Implementations belong to the host runtime."""

from collections.abc import Callable
from typing import Annotated, Protocol

from pydantic import Field, PositiveInt

from ai_read_harness.contracts import Contract, Identifier, JSONObject, NonnegativeInt
from ai_read_harness.models import ModelAdapter, ModelRequest, ModelResponse
from ai_read_harness.run.context import RunContext
from ai_read_harness.run.control import ExecutionControl
from ai_read_harness.tools import PreparedToolCall, ToolExecutionIntent, ToolExecutor
from ai_read_harness.tools.contracts import ToolResult
from ai_read_harness.tools.identity import tool_execution_id


class ToolExecutionRequest(Contract):
    """Position in a committed model decision, independent of worker and retry order."""

    decision_id: Identifier
    step: PositiveInt
    index: NonnegativeInt
    name: Annotated[Identifier, Field(max_length=64)]
    arguments: JSONObject

    def call_id(self, run_id: Identifier) -> str:
        return tool_execution_id(run_id, self.step, self.index)

    def intent(
        self, run_id: Identifier, prepared: PreparedToolCall
    ) -> ToolExecutionIntent:
        """Use the same effective arguments and policy for registration and replay."""
        call = prepared.call
        return ToolExecutionIntent(
            run_id=run_id,
            call_id=call.call_id,
            step=self.step,
            index=self.index,
            decision_id=self.decision_id,
            tool_name=call.name,
            arguments=call.arguments,
            idempotency_key=call.call_id,
            retry_policy=prepared.retry_policy,
        )


class AgentExecution(ExecutionControl, Protocol):
    """One Run attempt. Never share this handle with a successor."""

    @property
    def context(self) -> RunContext: ...

    async def invoke_model(
        self,
        model: ModelAdapter,
        request: ModelRequest,
        *,
        timeout_seconds: float,
        on_text: Callable[[str], None] | None = None,
    ) -> ModelResponse:
        """Cap the configured timeout at the Run deadline. Stream only on explicit support.

        Fall back before invocation only. Text deltas are provisional until terminal commit.
        """
        ...

    async def execute_tool(
        self,
        executor: ToolExecutor,
        request: ToolExecutionRequest,
    ) -> ToolResult:
        """Require a matching attempt and authorized view. Derive the ID with request.call_id.

        Obtain idempotency and retry policy from trusted bindings or business policy.
        Fence registration, slot allocation and settlement. Reuse only matching intents.
        Return only persisted success or final failure. Unknown outcomes require reconciliation.
        """
        ...
