import json

import pytest
from ai_read_harness.agent import (
    AgentCompleted,
    AgentResult,
    AgentStopped,
    AgentStopReason,
    AgentUsage,
    result_from_state,
    usage_from_state,
)
from ai_read_harness.agent.state import dump_state, initial_state, restore_state
from ai_read_harness.checkpoints.exceptions import InvalidCheckpoint
from pydantic import TypeAdapter, ValidationError

RESULT = TypeAdapter(AgentResult)
COUNTS = {"steps": 1, "reported_tokens": 12, "unknown_usage_steps": 0}


@pytest.mark.parametrize("change", [
    {"steps": 0}, {"steps": True}, {"reported_tokens": -1}, {"unknown_usage_steps": 2}, {"unknown_usage_steps": -1},
])
def test_invalid_counts(change):
    with pytest.raises(ValidationError):
        AgentUsage(**(COUNTS | change))


def test_complete_replay_and_usage_snapshot():
    state = initial_state({}) | COUNTS | {"answer": "  answer  "}
    result = result_from_state(state, run_id="run")
    assert isinstance(result, AgentCompleted)
    assert result.answer == "  answer  " and result.usage.total_tokens == 12
    assert RESULT.validate_json(RESULT.dump_json(result)) == result
    state.update(steps=2, unknown_usage_steps=1)
    assert result.usage.steps == 1
    assert usage_from_state(state).total_tokens is None
    assert usage_from_state(state).reported_tokens == 12


@pytest.mark.parametrize("reason", list(AgentStopReason))
def test_stopped_replay(reason):
    state = initial_state({}) | {"steps": 1, "stop_reason": reason,
                                "unknown_usage_steps": int(reason is AgentStopReason.USAGE_UNVERIFIABLE)}
    data = dump_state(state)
    assert json.loads(data)["stop_reason"] == reason.value
    restored = restore_state(data, run_id="run", identity={})
    assert restored["stop_reason"] is reason
    result = result_from_state(restored, run_id="run")
    assert isinstance(result, AgentStopped) and result.reason is reason
    assert RESULT.validate_json(RESULT.dump_json(result)) == result
    assert dump_state(restored) == data


def test_zero_step_preflight_stop():
    state = initial_state({}) | {"stop_reason": AgentStopReason.CONTEXT_LIMIT}
    result = result_from_state(state, run_id="run")
    assert isinstance(result, AgentStopped) and result.usage.total_tokens == 0


@pytest.mark.parametrize("fields", [
    {}, {"answer": ""}, {"answer": "  "}, {"answer": "ok", "reason": "AGENT_STEP_LIMIT"},
    {"reason": "BAD"}, {"answer": "ok", "status": "completed"},
    {"answer": "ok", "usage": COUNTS | {"steps": 0, "reported_tokens": 0}},
])
def test_invalid_public_result(fields):
    with pytest.raises(ValidationError):
        RESULT.validate_json(json.dumps({"usage": COUNTS} | fields))


@pytest.mark.parametrize("changes", [
    {"steps": 0, "answer": "ok"}, {"reported_tokens": 1}, {"answer": "", "steps": 1},
    {"steps": 1, "answer": "  "}, {"schema_version": 1}, {"stop_reason": "AGENT_USAGE_UNKNOWN"},
    {"stop_reason": "TOKEN_LIMIT_EXCEEDED"}, {"unknown_usage_steps": 1},
    {"answer": "ok", "steps": 1, "stop_reason": AgentStopReason.STEP_LIMIT},
])
def test_invalid_state_not_delivered_or_restored(changes):
    state = initial_state({}) | changes
    with pytest.raises(InvalidCheckpoint):
        restore_state(state, run_id="run", identity={})
    with pytest.raises(InvalidCheckpoint):
        result_from_state(state, run_id="run")


def test_active_state_is_not_a_result():
    with pytest.raises(InvalidCheckpoint):
        result_from_state(initial_state({}), run_id="run")
