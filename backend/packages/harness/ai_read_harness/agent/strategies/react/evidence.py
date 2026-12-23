"""Cross-check saved ReAct feedback without registering or executing any call."""

from collections.abc import Iterator

from ai_read_harness.agent.execution import ToolExecutionRequest
from ai_read_harness.agent.graph import ReadTools
from ai_read_harness.agent.state import AgentState, TurnToolResult
from ai_read_harness.checkpoints import InvalidCheckpoint
from ai_read_harness.contracts import canonical_json
from ai_read_harness.models import ModelToolCall
from ai_read_harness.tools import ToolCallRejected, ToolExecutionStatus, ToolExecutor

from .nodes.tool_node import rejection_payload, result_payload


def _feedback(
    state: AgentState,
) -> Iterator[tuple[int, str, ModelToolCall, TurnToolResult]]:
    for turn in state["committed_turns"]:
        for call, item in zip(turn.assistant.tool_calls, turn.results, strict=True):
            yield turn.step, turn.decision_id, call, item
    decision = state["decision"]
    if decision is not None:
        for item in state["current_results"].values():
            yield (
                state["steps"],
                decision.decision_id,
                decision.message.tool_calls[item.index],
                item,
            )


async def validate_tools(
    state: AgentState, executor: ToolExecutor, read: ReadTools
) -> None:
    """Verify only feedback already in the graph. Missing branches still use execute_tool."""
    ids = tuple(item.call_id for *_, item in _feedback(state))
    if not ids:
        return
    rows = await read(ids)
    for step, decision, call, item in _feedback(state):
        if canonical_json(call.arguments) != canonical_json(item.arguments):
            raise InvalidCheckpoint("Saved tool arguments changed")
        saved = rows.get(item.call_id)
        try:
            # An overlong name can never be in the authorized view. The live
            # node rejects it before constructing a bounded execution request.
            if len(call.name) > 64:
                raise ToolCallRejected(
                    item.call_id, "Unavailable", reason="TOOL_NOT_AVAILABLE"
                )
            prepared = executor.prepare(
                call_id=item.call_id, name=call.name, arguments=call.arguments
            )
            prepared.require_allowed_effect()
        except ToolCallRejected as error:
            if saved is not None:
                raise InvalidCheckpoint(
                    "Rejected tool has an execution record"
                ) from error
            expected = rejection_payload(error)
        else:
            request = ToolExecutionRequest(
                step=step,
                index=item.index,
                decision_id=decision,
                name=call.name,
                arguments=call.arguments,
            )
            intent = request.intent(executor.context.run_id, prepared)
            if (
                saved is None
                or saved.latest is None
                or saved.latest.run_attempt > executor.context.attempt
                or saved.record.status
                not in (ToolExecutionStatus.SUCCEEDED, ToolExecutionStatus.FAILED)
                or not saved.record.same_intent(intent)
            ):
                raise InvalidCheckpoint("Missing or inconsistent tool execution")
            expected = result_payload(saved.record.to_tool_result())
        if canonical_json(expected) != canonical_json(item.payload):
            raise InvalidCheckpoint("Tool feedback differs from confirmed outcome")
