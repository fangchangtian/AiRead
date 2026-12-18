"""Stage 2 acceptance using serialized facts, without a scheduler, graph or database."""

from datetime import UTC, datetime

import pytest
from ai_read_harness.agent.execution import ToolExecutionRequest
from ai_read_harness.agent.state import (
    ModelDecision,
    ToolResults,
    TurnToolResult,
    commit_turn_update,
    dump_state,
    initial_state,
    merge_tool_results,
    restore_state,
    result_delta,
)
from ai_read_harness.checkpoints.exceptions import InvalidCheckpoint
from ai_read_harness.models import ModelMessage, ModelTool, ModelToolCall
from ai_read_harness.tools.execution import (
    ToolAttemptStatus,
    ToolExecution,
    ToolExecutionRecord,
    ToolExecutionStatus,
)
from langgraph.channels import BinaryOperatorAggregate

RUN = "turn-recovery"
NOW = datetime(2026, 12, 16, tzinfo=UTC)


def pending(index, call):
    request = ToolExecutionRequest(
        decision_id="d2", step=2, index=index, name=call.name, arguments=call.arguments
    )
    call_id = request.call_id(RUN)
    return ToolExecution(
        record=ToolExecutionRecord(
            run_id=RUN,
            call_id=call_id,
            decision_id=request.decision_id,
            step=request.step,
            index=index,
            tool_name=request.name,
            arguments=request.arguments,
            idempotency_key=call_id,
            created_at=NOW,
        )
    )


def succeed(execution, output):
    return execution.settle(
        attempt_id=execution.latest.attempt_id,
        run_attempt=execution.latest.run_attempt,
        at=NOW,
        status=ToolAttemptStatus.SUCCEEDED,
        result=output,
    )


def test_four_calls_recover_result_before_graph_commit():
    tools = (
        ModelTool(
            name="test__record", description="Record", input_schema={"type": "object"}
        ),
    )
    identity = {"tools": [t.model_dump(mode="json") for t in tools]}
    calls = tuple(
        ModelToolCall(provider_call_id=key, name=tools[0].name, arguments={"key": key})
        for key in "ABCD"
    )
    decision = ModelDecision(
        decision_id="d2",
        available_tools=tools,
        message=ModelMessage(role="assistant", tool_calls=calls),
    )
    snapshot = dump_state(initial_state(identity) | {"steps": 2, "decision": decision})
    intents = [pending(i, call) for i, call in enumerate(calls)]
    a, b, c = (item.start(run_attempt=1, at=NOW) for item in intents[:3])
    b = succeed(b, "B")
    # The process stops before B reaches the graph and before D starts.
    saved = [item.model_dump_json() for item in (a, b, c, intents[3])]
    state = restore_state(snapshot, run_id=RUN, identity=identity, expected_tools=tools)
    assert state["steps"] == 2 and not state["current_results"]
    a, b, c, d = map(ToolExecution.model_validate_json, saved)
    assert b.record.same_intent(
        pending(1, state["decision"].message.tool_calls[1]).record
    )
    assert b.record.to_tool_result().output == "B"
    with pytest.raises(ValueError):
        b.start(run_attempt=2, at=NOW)

    a = a.mark_lost(successor_run_attempt=2)
    c = c.mark_lost(successor_run_attempt=2)
    with pytest.raises(ValueError):
        a.record.to_tool_result()
    with pytest.raises(ValueError):
        a.reconcile(
            attempt_id=a.latest.attempt_id, outcome=ToolExecutionStatus.RETRYING, at=NOW
        )
    # Simulated independent confirmation of external effects, not a second dispatch.
    a = a.reconcile(
        attempt_id=a.latest.attempt_id,
        outcome=ToolExecutionStatus.SUCCEEDED,
        at=NOW,
        result="A",
    )
    c = c.reconcile(
        attempt_id=c.latest.attempt_id,
        outcome=ToolExecutionStatus.SUCCEEDED,
        at=NOW,
        result="C",
    )
    d = succeed(d.start(run_attempt=2, at=NOW), "D")
    assert d.latest.attempt_no == 1 and d.latest.run_attempt == 2

    channel = BinaryOperatorAggregate(ToolResults, merge_tool_results)
    for item in (b, d, c, b, a):
        result = item.record.to_tool_result()
        turn_result = TurnToolResult(
            call_id=result.call.call_id,
            index=item.record.index,
            arguments=result.call.arguments,
            payload={"output": result.output},
        )
        channel.update([result_delta(state, turn_result, run_id=RUN, decision_id="d2")])
    state["current_results"] = channel.get()
    update = commit_turn_update(state, run_id=RUN)
    channel.update([update["current_results"]])
    committed = state | update | {"current_results": channel.get()}
    restored = restore_state(dump_state(committed), run_id=RUN, identity=identity)
    assert restored["decision"] is None and restored["current_results"] == {}
    assert restored["steps"] == 2
    (turn,) = restored["committed_turns"]
    assert [r.payload["output"] for r in turn.results] == list("ABCD")
    with pytest.raises(InvalidCheckpoint):
        commit_turn_update(restored, run_id=RUN)
