"""One Send, one logical position. Never turn an uncertain outcome into feedback."""

from typing_extensions import TypedDict
from langgraph.runtime import Runtime

from ai_read_harness.agent.execution import ToolExecutionRequest
from ai_read_harness.agent.graph import AgentRuntimeContext
from ai_read_harness.agent.state import ToolResults, TurnToolResult
from ai_read_harness.checkpoints import InvalidCheckpoint
from ai_read_harness.contracts import JSONObject, canonical_json
from ai_read_harness.models import ModelToolCall
from ai_read_harness.tools import ToolCallRejected, ToolResult
from ai_read_harness.tools.identity import tool_execution_id


class ToolTask(TypedDict):
    step: int
    decision_id: str
    index: int
    call: ModelToolCall


def rejection_payload(error: ToolCallRejected) -> JSONObject:
    if error.code == "TOOL_SCHEMA_VIOLATION":
        return {"error_code": "TOOL_SCHEMA_VIOLATION"}
    if error.code in {"TOOL_NOT_AVAILABLE", "TOOL_EFFECT_DENIED"}:
        return {"error_code": "TOOL_NOT_AVAILABLE"}
    raise error


def result_payload(result: ToolResult) -> JSONObject:
    # Keep handler diagnostics and arbitrary codes outside the model request.
    if result.error_code is None:
        return {"output": result.output}
    return {"error_code": "TOOL_EXECUTION_ERROR"}


async def tool_node(
    task: ToolTask, runtime: Runtime[AgentRuntimeContext]
) -> dict[str, ToolResults]:
    ctx = runtime.context
    execution = ctx.execution
    await execution.ensure_active()
    call, index = task["call"], task["index"]
    call_id = tool_execution_id(execution.context.run_id, task["step"], index)
    payload: JSONObject
    if call.name not in ctx.config.allowed_tools:
        payload = {"error_code": "TOOL_NOT_AVAILABLE"}
    else:
        request = ToolExecutionRequest(
            decision_id=task["decision_id"],
            step=task["step"],
            index=index,
            name=call.name,
            arguments=call.arguments,
        )
        try:
            result = await execution.execute_tool(ctx.tool_executor, request)
        except ToolCallRejected as error:
            payload = rejection_payload(error)
        else:
            if (
                result.call.call_id != call_id
                or result.call.name != call.name
                or canonical_json(result.call.arguments)
                != canonical_json(call.arguments)
            ):
                raise InvalidCheckpoint("Tool result does not match the model call")
            payload = result_payload(result)
    item = TurnToolResult(
        call_id=call_id, index=index, arguments=call.arguments, payload=payload
    )
    return {"current_results": {call_id: item}}
