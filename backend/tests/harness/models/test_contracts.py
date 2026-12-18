import pytest
from pydantic import ValidationError

from ai_read_harness.models import (
    FinishReason, ModelCapabilities, ModelMessage, ModelRequest, ModelResponse, ModelTool, ModelToolCall, ModelUsage,
)


CALL = ModelToolCall(provider_call_id="wire-1", name="lookup", arguments={"page": 1})
DECISION = ModelMessage(role="assistant", tool_calls=(CALL,))
RESULT = ModelMessage(role="tool", tool_call_id="wire-1", content="found")


@pytest.mark.parametrize("fields", [
    {"role": "user", "tool_calls": (CALL,)},
    {"role": "assistant", "tool_calls": (CALL, CALL)},
    {"role": "tool", "content": "missing id"},
    {"role": "system", "content": "unexpected id", "tool_call_id": "wire-1"},
])
def test_message_enforces_role_and_provider_id_constraints(fields):
    with pytest.raises(ValidationError):
        ModelMessage.model_validate(fields)


def test_request_rejects_duplicate_tool_names():
    tool = ModelTool(name="lookup", description="Search", input_schema={})
    with pytest.raises(ValidationError, match="Tool names must be unique"):
        ModelRequest(model="reader", messages=(DECISION, RESULT), tools=(tool, tool), max_output_tokens=32)


def test_request_round_trip_excludes_execution_timeout():
    request = ModelRequest(model="reader", messages=(DECISION, RESULT), max_output_tokens=32)
    assert ModelRequest.model_validate_json(request.model_dump_json()) == request
    with pytest.raises(ValidationError, match="extra_forbidden"):
        ModelRequest.model_validate({**request.model_dump(), "timeout_seconds": 5})


@pytest.mark.parametrize("messages", [(DECISION,), (RESULT,), (DECISION, RESULT, RESULT)])
def test_tool_messages_must_resolve_each_call_once(messages):
    with pytest.raises(ValidationError):
        ModelRequest(model="reader", messages=messages, max_output_tokens=32)


@pytest.mark.parametrize(("reason", "message", "wire_value"), [
    (FinishReason.STOP, ModelMessage(role="assistant", content="done"), "stop"),
    (FinishReason.TOOL_CALLS, DECISION, "tool_calls"),
    (FinishReason.LENGTH, ModelMessage(role="assistant", content="partial"), "length"),
])
def test_finish_reason_json_round_trip(reason, message, wire_value):
    response = ModelResponse(finish_reason=reason, message=message, usage=ModelUsage(input_tokens=5))
    assert response.model_dump(mode="json")["finish_reason"] == wire_value
    restored = ModelResponse.model_validate_json(response.model_dump_json())
    assert restored.finish_reason is reason
    assert restored.usage.total_tokens is None


def test_strict_response_rejects_raw_python_strings_and_truncated_calls():
    with pytest.raises(ValidationError):
        ModelResponse.model_validate({"finish_reason": "tool_calls", "message": DECISION})
    with pytest.raises(ValidationError):
        ModelResponse(finish_reason=FinishReason.LENGTH, message=DECISION)


def test_streaming_capability_distinguishes_unknown_from_unsupported():
    assert ModelCapabilities().supports_streaming is None
    assert ModelCapabilities(supports_streaming=False).supports_streaming is False
    assert ModelCapabilities(supports_streaming=True).supports_streaming is True
