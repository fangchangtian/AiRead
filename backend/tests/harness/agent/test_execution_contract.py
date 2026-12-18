from inspect import Parameter, iscoroutinefunction, signature

import pytest
from ai_read_harness.agent import AgentExecution, ToolExecutionRequest
from ai_read_harness.tools.identity import tool_execution_id
from pydantic import ValidationError


def test_attempt_port():
    assert isinstance(AgentExecution.context, property) and AgentExecution.context.fset is None
    for method in (AgentExecution.ensure_active, AgentExecution.invoke_model, AgentExecution.execute_tool):
        assert iscoroutinefunction(method)
    params = signature(AgentExecution.invoke_model).parameters
    assert list(params) == ["self", "model", "request", "timeout_seconds", "on_text"]
    assert params["timeout_seconds"].kind is Parameter.KEYWORD_ONLY
    assert params["timeout_seconds"].default is Parameter.empty
    assert params["on_text"].default is None
    assert list(signature(AgentExecution.execute_tool).parameters) == ["self", "executor", "request"]
    assert not hasattr(AgentExecution, "checkpoint")


CALL = dict(decision_id="turn-2", step=2, index=0, name="book__search", arguments={"query": "A"})


def test_call_position_survives_replay():
    request = ToolExecutionRequest(**CALL)
    replay = ToolExecutionRequest.model_validate_json(request.model_dump_json())
    assert request.call_id("run") == replay.call_id("run") == tool_execution_id("run", 2, 0)
    assert replay.call_id("other") != request.call_id("run")
    assert ToolExecutionRequest(**(CALL | {"index": 1})).call_id("run") != request.call_id("run")


@pytest.mark.parametrize("invalid", [
    {"step": 0}, {"index": -1}, {"index": False}, {"decision_id": ""}, {"name": "x" * 65},
    {"retry_policy": "safe"}, {"idempotency_key": "user"}, {"call_id": "fake"}, {"run_attempt": 1},
])
def test_request_rejects_invalid_positions_and_untrusted_metadata(invalid):
    with pytest.raises(ValidationError):
        ToolExecutionRequest(**(CALL | invalid))
