import json
from itertools import permutations

import pytest
from ai_read_harness.agent.state import (
    ModelDecision,
    ToolResults,
    TurnToolResult,
    commit_turn_update,
    dump_state,
    initial_state,
    input_fingerprint,
    merge_tool_results,
    restore_state,
    result_delta,
    validate_state_invariants,
)
from ai_read_harness.agent.stopping import AgentStopReason
from ai_read_harness.checkpoints.exceptions import InvalidCheckpoint
from ai_read_harness.models import ModelMessage, ModelTool, ModelToolCall
from ai_read_harness.tools.identity import tool_execution_id
from langgraph.channels import BinaryOperatorAggregate
from pydantic import ValidationError

IDENTITY = {"tools": ["search"], "prompt": {"query": "韩愈", "version": 1}}
RUN = "run-1"


def pending():
    state = initial_state(IDENTITY)
    calls = tuple(ModelToolCall(provider_call_id=f"p{i}", name="search", arguments={"i": i})
                  for i in range(3))
    state["steps"] = 2
    state["reported_tokens"] = 100
    state["unknown_usage_steps"] = 1
    state["decision"] = ModelDecision(
        decision_id="d2", message=ModelMessage(role="assistant", tool_calls=calls),
        available_tools=(ModelTool(name="search", description="Search", input_schema={}),),
    )
    return state


def result(i, **changes):
    fields = dict(call_id=tool_execution_id(RUN, 2, i), index=i,
                  arguments={"n": i}, payload={"output": i})
    return TurnToolResult(**(fields | changes))


def delta(state, item):
    return result_delta(state, item, run_id=RUN, decision_id="d2")


TOOLS = (ModelTool(name="search", description="Search", input_schema={}),)


def restore(snapshot):
    return restore_state(snapshot, run_id=RUN, identity=IDENTITY, expected_tools=TOOLS)


def test_pending_requires_independent_authorized_snapshot():
    state = pending()
    with pytest.raises(InvalidCheckpoint):
        restore_state(state, run_id=RUN, identity=IDENTITY)


@pytest.mark.parametrize("change", ["missing", "extra", "duplicate", "order", "description", "schema"])
def test_pending_tool_snapshot_changes(change):
    other = ModelTool(name="read", description="Read", input_schema={"const": False})
    tools = (*TOOLS, other)
    state = pending()
    state["decision"] = state["decision"].model_copy(update={"available_tools": tools})
    raw = json.loads(dump_state(state))
    saved = raw["decision"]["available_tools"]
    if change == "missing":
        saved.clear()
    elif change == "extra":
        saved.append(dict(saved[0], name="extra"))
    elif change == "duplicate":
        saved.append(saved[0])
    elif change == "order":
        saved.reverse()
    elif change == "description":
        saved[0]["description"] = "changed"
    else:
        saved[1]["input_schema"]["const"] = 0
    with pytest.raises(InvalidCheckpoint):
        restore_state(raw, run_id=RUN, identity=IDENTITY, expected_tools=tools)


def test_identity_and_independent_initial_values():
    assert input_fingerprint(IDENTITY) == input_fingerprint(
        {"prompt": {"version": 1, "query": "韩愈"}, "tools": ["search"]})
    a, b = initial_state(IDENTITY), initial_state(IDENTITY)
    assert a["committed_turns"] is not b["committed_turns"]
    assert a["current_results"] is not b["current_results"]
    assert restore(dump_state(a)) == a
    with pytest.raises(InvalidCheckpoint):
        restore_state(a, run_id=RUN, identity={"tools": []})


@pytest.mark.parametrize("terminal", [{"answer": "done"}, {"stop_reason": AgentStopReason.TOKEN_BUDGET},
                                      {"stop_reason": AgentStopReason.USAGE_UNVERIFIABLE, "unknown_usage_steps": 1}])
def test_terminal_round_trip(terminal):
    state = initial_state(IDENTITY) | {"steps": 1} | terminal
    assert restore(dump_state(state)) == state


def test_partial_turn_round_trip_and_ownership():
    state = pending()
    state["current_results"] = delta(state, result(1))
    validate_state_invariants(state, run_id=RUN)
    with pytest.raises(InvalidCheckpoint):
        validate_state_invariants(state, run_id="other")
    for snapshot in (state, dump_state(state), json.loads(dump_state(state))):
        resumed = restore(snapshot)
        assert resumed == state
        assert isinstance(resumed["decision"].message, ModelMessage)
        assert isinstance(next(iter(resumed["current_results"].values())), TurnToolResult)
    with pytest.raises(InvalidCheckpoint):
        restore_state(state, run_id="other", identity=IDENTITY, expected_tools=TOOLS)
    with pytest.raises(InvalidCheckpoint):
        commit_turn_update(state, run_id=RUN)


@pytest.mark.parametrize("order", list(permutations(range(3))))
def test_concurrent_results_commit_in_request_order_and_reset(order):
    state = pending()
    items = [result(0), result(1, payload={"error_code": "FAILED"}), result(2)]
    # Exercise LangGraph's actual reducer channel without building an Agent graph.
    channel = BinaryOperatorAggregate(ToolResults, merge_tool_results)
    channel.update([delta(state, items[i]) for i in order])
    channel.update([{}])
    state["current_results"] = channel.get()
    update = commit_turn_update(state, run_id=RUN)
    from ai_read_harness.agent.context import to_tool_interaction
    assistant, *replies = to_tool_interaction(update["committed_turns"][0]).messages
    assert [c.arguments for c in assistant.tool_calls] == [item.arguments for item in items]
    assert [m.tool_call_id for m in replies] == ["p0", "p1", "p2"]
    assert [json.loads(m.content) for m in replies] == [item.payload for item in items]
    assert not state["committed_turns"] and len(state["current_results"]) == 3
    channel.update([update["current_results"]])
    committed = restore(state | update | {"current_results": channel.get()})
    assert committed["decision"] is None and committed["current_results"] == {}
    with pytest.raises(InvalidCheckpoint):
        commit_turn_update(committed, run_id=RUN)
    with pytest.raises(InvalidCheckpoint):
        restore(committed | {"committed_turns": committed["committed_turns"]*2})


def test_replay_is_idempotent_and_conflicts_are_rejected():
    state = pending()
    left = delta(state, result(0))
    assert merge_tool_results(left, left) == left
    assert len(merge_tool_results(left, delta(state, result(1)))) == 2
    assert len(left) == 1
    with pytest.raises(InvalidCheckpoint):
        merge_tool_results(left, delta(state, result(0, payload={"output": False})))
    with pytest.raises(InvalidCheckpoint):
        merge_tool_results(left, {"wrong": result(1)})
    with pytest.raises(InvalidCheckpoint):
        result_delta(state, result(0), run_id=RUN, decision_id="old")
    with pytest.raises(InvalidCheckpoint):
        delta(state, result(3))


@pytest.mark.parametrize("changes", [
    {"steps": -1}, {"steps": True}, {"steps": 0}, {"unknown_usage_steps": 3},
    {"reported_tokens": -1}, {"schema_version": 1}, {"schema_version": 2}, {"answer": "done"},
    {"decision": None, "answer": "done", "stop_reason": "AGENT_STEP_LIMIT"},
    {"decision": None, "stop_reason": "bad"}, {"unexpected": 1},
    {"decision": None, "current_results": {result(0).call_id: result(0)}},
    {"current_results": {"wrong": result(0)}},
    {"current_results": {result(3).call_id: result(3)}},
])
def test_invalid_snapshot(changes):
    with pytest.raises(InvalidCheckpoint):
        restore(pending() | changes)
    with pytest.raises(InvalidCheckpoint):
        validate_state_invariants(pending() | changes, run_id=RUN)


def test_missing_fields_and_invalid_decisions():
    state = pending()
    del state["reported_tokens"]
    with pytest.raises(InvalidCheckpoint):
        restore(state)
    with pytest.raises(ValidationError):
        ModelDecision(decision_id="d", message=ModelMessage(role="assistant", content="done"),
                      available_tools=())


@pytest.mark.parametrize("payload", [{}, {"output": 1, "error_code": "X"}, {"error_code": ""}])
def test_invalid_payload(payload):
    with pytest.raises(ValidationError):
        result(0, payload=payload)
