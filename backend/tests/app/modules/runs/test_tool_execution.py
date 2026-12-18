from uuid import uuid4

import pytest
from sqlalchemy.exc import SQLAlchemyError

from ai_read_harness.checkpoints.state import AgentState, InvalidCheckpoint, ToolOutcomeUnknown
from ai_read_harness.exceptions import ToolExecutionError
from ai_read_harness.run.context import RunContext
from ai_read_harness.tools import ToolBinding, ToolCallRejected, ToolExecutor, ToolRegistry
from app.modules.runs.execution import CheckpointWriteFailed, RunExecution
from app.modules.runs.repository import AgentRun


class Checkpoints:
    def __init__(self):
        self.run_id = uuid4()
        self.snapshot = AgentState().model_dump(mode="json")
        self.revision = 0
        self.fail_write = False

    def attempt(self, number):
        run = AgentRun(id=self.run_id, attempt=number, checkpoint=self.snapshot, checkpoint_revision=self.revision)
        context = RunContext("thread", str(self.run_id), None, "v1")
        return RunExecution(self, run, context)

    async def save_checkpoint(self, run_id, attempt, revision, state):
        assert run_id == self.run_id and revision == self.revision
        if self.fail_write:
            raise SQLAlchemyError("injected checkpoint write failure")
        self.snapshot = state.model_dump(mode="json")
        self.revision += 1
        return self.revision


def run_tool(execution, handler, *, retry_safe=False, arguments=None, context=None):
    tool = ToolBinding(
        source="remote", name="lookup", description="Look up a term", retry_safe=retry_safe,
        input_schema={"type": "object", "required": ["query"]}, handler=handler,
    )
    registry = ToolRegistry()
    registry.register(tool)
    view = registry.view(context or execution.context, allowed_names=[tool.public_name])
    return execution.execute_tool(
        ToolExecutor(view, default_timeout_seconds=3), call_id="step1:call1", name=tool.public_name,
        arguments={"query": "alpha"} if arguments is None else arguments, step="tool", next_step="model",
    )


async def test_intent_write_failure_or_rejection_never_dispatches_tool():
    storage = Checkpoints()
    execution = storage.attempt(1)

    async def never(call, context):
        pytest.fail("Handler entered before a validated intent was committed")

    with pytest.raises(ToolCallRejected):
        await run_tool(execution, never, arguments={})
    with pytest.raises(InvalidCheckpoint, match="different Run context"):
        await run_tool(execution, never, context=RunContext("other", "other", None, "v1"))
    storage.fail_write = True
    with pytest.raises(CheckpointWriteFailed):
        await run_tool(execution, never)
    assert storage.revision == 0


@pytest.mark.parametrize("known_failure", [False, True])
async def test_checkpoint_order_and_result_replay_after_takeover(known_failure):
    storage = Checkpoints()
    calls = []

    async def handler(call, context):
        assert storage.snapshot["pending_tool"] == call.model_dump()
        assert storage.snapshot["tool_results"] == []
        calls.append(call.call_id)
        if known_failure:
            raise ToolExecutionError("Remote service confirmed failure")
        return {"result": "alpha"}

    args = {"query": "alpha", "option": True}
    result = await run_tool(storage.attempt(1), handler, arguments=args)
    assert storage.snapshot["step"] == "model" and storage.snapshot["pending_tool"] is None
    assert result.error_code == ("TOOL_EXECUTION_ERROR" if known_failure else None)
    recovered = await run_tool(storage.attempt(2), handler, arguments={"option": True, "query": "alpha"})
    assert recovered == result
    with pytest.raises(InvalidCheckpoint, match="different call"):
        await run_tool(storage.attempt(2), handler, arguments={"query": "alpha", "option": 1})
    assert calls == ["step1:call1"] and storage.revision == 2


@pytest.mark.parametrize("retry_safe", [False, True])
async def test_disconnect_preserves_intent_and_only_safe_takeover_dispatches_again(retry_safe):
    storage = Checkpoints()
    dispatches = []

    async def handler(call, context):
        dispatches.append((call.call_id, call.arguments, call.retry_safe))
        if len(dispatches) == 1:
            raise ConnectionError("Connection lost after dispatch")
        return "confirmed"

    with pytest.raises(ToolOutcomeUnknown) as first:
        await run_tool(storage.attempt(1), handler, retry_safe=retry_safe)
    assert first.value.call_id == "step1:call1"
    assert storage.snapshot["pending_tool"]["retry_safe"] is retry_safe
    assert storage.snapshot["tool_results"] == []
    if retry_safe:
        result = await run_tool(storage.attempt(2), handler, retry_safe=True)
        assert result.output == "confirmed" and dispatches == [dispatches[0], dispatches[0]]
        assert storage.snapshot["pending_tool"] is None
    else:
        with pytest.raises(ToolOutcomeUnknown) as recovered:
            await run_tool(storage.attempt(2), handler)
        assert recovered.value.call_id == "step1:call1" and len(dispatches) == 1
