"""Pure Agent policy. Runtime ownership checks precede these decisions."""

from enum import StrEnum

from ai_read_harness.context.budget import preflight_budget, remaining_run_tokens
from ai_read_harness.exceptions import ConfigurationError
from ai_read_harness.models import (
    FinishReason,
    InputTokenCount,
    ModelCapabilities,
    ModelRequest,
)
from ai_read_harness.models.exceptions import ModelCapabilityError

from .config import AgentLimits


class AgentStopReason(StrEnum):
    REQUIRED_CONTEXT_MISSING = "AGENT_REQUIRED_CONTEXT_MISSING"
    STEP_LIMIT = "AGENT_STEP_LIMIT"
    TOKEN_BUDGET = "AGENT_TOKEN_BUDGET"
    CONTEXT_LIMIT = "AGENT_CONTEXT_LIMIT"
    USAGE_UNVERIFIABLE = "AGENT_USAGE_UNVERIFIABLE"
    OUTPUT_TRUNCATED = "AGENT_OUTPUT_TRUNCATED"
    FALLBACK_FAILED = "AGENT_FALLBACK_FAILED"


def check_before_model(
    *,
    limits: AgentLimits,
    steps: int,
    reported_tokens: int,
    unknown_usage_steps: int,
) -> AgentStopReason | None:
    """Check cumulative limits before constructing a new request."""
    if steps >= limits.max_steps:
        return AgentStopReason.STEP_LIMIT
    budget = limits.max_total_tokens
    if budget is not None:
        if unknown_usage_steps:
            return AgentStopReason.USAGE_UNVERIFIABLE
        if reported_tokens >= budget:
            return AgentStopReason.TOKEN_BUDGET
    return None


def check_request_budget(
    *,
    limits: AgentLimits,
    reported_tokens: int,
    request: ModelRequest,
    capabilities: ModelCapabilities,
    input_count: InputTokenCount,
    estimated_margin: int = 0,
) -> AgentStopReason | None:
    """After check_before_model, preflight the final request, including any policy edits."""
    if capabilities.context_window is None:
        raise ConfigurationError(
            "Agent execution requires a configured model context window"
        )
    if request.tools and capabilities.supports_tools is not True:
        raise ModelCapabilityError("This model is not configured for tool calls")
    maximum = capabilities.max_output_tokens
    if maximum is not None and request.max_output_tokens > maximum:
        raise ModelCapabilityError("Requested output exceeds the model output limit")
    if request.max_output_tokens >= capabilities.context_window:
        raise ConfigurationError("Output reserve leaves no space for required input")
    rejection = preflight_budget(
        input_count,
        estimated_margin=estimated_margin,
        window=capabilities.context_window,
        reserve=request.max_output_tokens,
        remaining_tokens=remaining_run_tokens(limits.max_total_tokens, reported_tokens),
    ).rejection
    if rejection == "TOKEN_LIMIT_EXCEEDED":
        return AgentStopReason.CONTEXT_LIMIT
    if rejection == "AGENT_TOKEN_BUDGET":
        return AgentStopReason.TOKEN_BUDGET
    return None


def check_response_usage(
    *, limits: AgentLimits, reported_tokens: int, unknown_usage_steps: int
) -> AgentStopReason | None:
    """The same strict budget applies to new and restored answers."""
    budget = limits.max_total_tokens
    if budget is not None:
        if unknown_usage_steps:
            return AgentStopReason.USAGE_UNVERIFIABLE
        if reported_tokens > budget:
            return AgentStopReason.TOKEN_BUDGET
    return None


def check_after_model(
    *,
    limits: AgentLimits,
    steps: int,
    reported_tokens: int,
    unknown_usage_steps: int,
    finish_reason: FinishReason,
) -> AgentStopReason | None:
    """Counters already include this complete response. Only tool calls require another step."""
    reason = check_response_usage(
        limits=limits,
        reported_tokens=reported_tokens,
        unknown_usage_steps=unknown_usage_steps,
    )
    if reason:
        return reason
    if finish_reason is FinishReason.LENGTH:
        return AgentStopReason.OUTPUT_TRUNCATED
    if finish_reason is FinishReason.STOP:
        return None
    if finish_reason is not FinishReason.TOOL_CALLS:
        raise ValueError("Unsupported model finish reason")
    return check_before_model(
        limits=limits,
        steps=steps,
        reported_tokens=reported_tokens,
        unknown_usage_steps=unknown_usage_steps,
    )
