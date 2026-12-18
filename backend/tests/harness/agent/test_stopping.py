import pytest
from ai_read_harness.agent import (
    AgentLimits,
    check_after_model,
    check_before_model,
    check_request_budget,
)
from ai_read_harness.agent import AgentStopReason as Reason
from ai_read_harness.models import (
    FinishReason,
    InputTokenCount,
    ModelCapabilities,
    ModelMessage,
    ModelRequest,
)
from ai_read_harness.models.exceptions import ModelCapabilityError

LIMITS = AgentLimits(max_steps=3, max_total_tokens=100)


@pytest.mark.parametrize("steps,tokens,unknown,expected", [
    (3, 100, 1, Reason.STEP_LIMIT), (2, 100, 1, Reason.USAGE_UNVERIFIABLE),
    (2, 100, 0, Reason.TOKEN_BUDGET), (2, 99, 0, None),
])
def test_precedence_before_model(steps, tokens, unknown, expected):
    assert check_before_model(limits=LIMITS, steps=steps, reported_tokens=tokens,
                              unknown_usage_steps=unknown) is expected


@pytest.mark.parametrize("finish,steps,tokens,unknown,expected", [
    (FinishReason.STOP, 3, 100, 0, None),
    (FinishReason.STOP, 3, 101, 0, Reason.TOKEN_BUDGET),
    (FinishReason.STOP, 2, 50, 1, Reason.USAGE_UNVERIFIABLE),
    (FinishReason.LENGTH, 3, 100, 0, Reason.OUTPUT_TRUNCATED),
    (FinishReason.LENGTH, 3, 101, 0, Reason.TOKEN_BUDGET),
    (FinishReason.LENGTH, 3, 101, 1, Reason.USAGE_UNVERIFIABLE),
    (FinishReason.TOOL_CALLS, 3, 100, 0, Reason.STEP_LIMIT),
    (FinishReason.TOOL_CALLS, 2, 100, 0, Reason.TOKEN_BUDGET),
    (FinishReason.TOOL_CALLS, 2, 99, 0, None),
])
def test_response_precedence(finish, steps, tokens, unknown, expected):
    assert check_after_model(limits=LIMITS, steps=steps, reported_tokens=tokens,
                             unknown_usage_steps=unknown, finish_reason=finish) is expected


def test_unknown_usage_without_budget():
    kwargs = dict(limits=AgentLimits(max_steps=2), steps=1, reported_tokens=0, unknown_usage_steps=1)
    assert check_before_model(**kwargs) is None
    assert check_after_model(**kwargs, finish_reason=FinishReason.STOP) is None


def preflight(window, output, spent):
    request = ModelRequest(model="test", max_output_tokens=output,
                           messages=(ModelMessage(role="user", content="question"),))
    return check_request_budget(
        limits=LIMITS, reported_tokens=spent, request=request,
        capabilities=ModelCapabilities(context_window=window, max_output_tokens=80),
        input_count=InputTokenCount(tokens=20, precision="exact"),
    )


def test_model_capability_is_not_context_exhaustion():
    with pytest.raises(ModelCapabilityError):
        preflight(1000, 100, 0)
    assert preflight(99, 80, 1) is Reason.CONTEXT_LIMIT
    assert preflight(100, 80, 1) is Reason.TOKEN_BUDGET
    assert preflight(100, 80, 0) is None
