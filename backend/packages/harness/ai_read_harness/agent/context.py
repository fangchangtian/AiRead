from types import MappingProxyType
from typing import Protocol

from ai_read_harness.context.contracts import ContextCall, ToolInteraction
from ai_read_harness.contracts import canonical_json, same_contracts
from ai_read_harness.models import ModelCapabilities, ModelMessage, ModelRequest
from ai_read_harness.run.context import RunContext
from ai_read_harness.tools.registry import ToolView

from .config import AgentConfig, PolicyIdentity
from .input import AgentInput
from .progress import ProgressPolicy, degradation_reason
from .state import AgentState, CommittedToolTurn, validate_state_invariants
from .stopping import AgentStopReason, check_before_model


class BeforeModelCheck(Protocol):
    @property
    def identity(self) -> PolicyIdentity:
        """Stable behavior and settings, excluding credentials and live authorization."""
        ...

    async def check(self, context: RunContext, request: ModelRequest) -> None: ...


def to_tool_interaction(turn: CommittedToolTurn) -> ToolInteraction:
    calls = []
    replies = []
    for call, result in zip(turn.assistant.tool_calls, turn.results, strict=True):
        calls.append(call.model_copy(update={"arguments": result.arguments}, deep=True))
        replies.append(
            ModelMessage(
                role="tool",
                tool_call_id=call.provider_call_id,
                content=canonical_json(result.payload),
            )
        )
    return ToolInteraction(
        turn.step,
        turn.decision_id,
        (turn.assistant.model_copy(update={"tool_calls": tuple(calls)}), *replies),
        tuple(r.call_id for r in turn.results),
    )


def authorized_tools(config, view):
    tools = view.model_tools()
    if tuple(t.name for t in tools) != config.allowed_tools:
        raise ValueError("Tool view does not match Agent allowlist")
    return tuple(t.model_copy(deep=True) for t in tools)


def effective_tools(config, view, state, progress=None):
    tools = authorized_tools(config, view)
    if degradation_reason(state, config.limits, progress) is not None:
        return ()
    return tools


def build_context_call(
    *,
    input: AgentInput,
    config: AgentConfig,
    state: AgentState,
    run: RunContext,
    view: ToolView,
    capabilities: ModelCapabilities,
    progress: ProgressPolicy | None = None,
) -> ContextCall | AgentStopReason:
    if run != view.context:
        raise ValueError("Tool view belongs to another attempt")
    validate_state_invariants(state, run_id=run.run_id)
    if state["decision"] or state["answer"] or state["stop_reason"]:
        raise ValueError("State is not awaiting a model response")
    reason = check_before_model(
        limits=config.limits,
        steps=state["steps"],
        reported_tokens=state["reported_tokens"],
        unknown_usage_steps=state["unknown_usage_steps"],
    )
    if reason:
        return reason
    degrade = degradation_reason(state, config.limits, progress)
    tools = effective_tools(config, view, state, progress)
    instructions = input.instructions
    if degrade is not None:
        instructions = (
            config.fallback_instructions
            if not instructions
            else instructions + "\n" + config.fallback_instructions
        )
    limit = config.limits.max_total_tokens
    return ContextCall(
        run=run,
        step=state["steps"] + 1,
        task=input.task,
        system_instructions=config.instructions,
        task_instructions=instructions,
        initial_context=input.context.model_copy(deep=True),
        interactions=tuple(map(to_tool_interaction, state["committed_turns"])),
        model_settings=config.model_settings,
        capabilities=capabilities,
        tools=tools,
        tool_output_fields=MappingProxyType(
            {} if degrade is not None else dict(view.context_output_fields())
        ),
        remaining_agent_tokens=None
        if limit is None
        else limit - state["reported_tokens"],
    )


def rejection_reason(result):
    from ai_read_harness.context import ContextRejectionReason

    if result.reason == ContextRejectionReason.MISSING_REQUIRED_MATERIAL:
        return AgentStopReason.REQUIRED_CONTEXT_MISSING
    if not result.budget or result.budget.fits:
        raise ValueError("Missing budget violation")
    return (
        AgentStopReason.CONTEXT_LIMIT
        if "CONTEXT_WINDOW" in result.budget.violations
        else AgentStopReason.TOKEN_BUDGET
    )


async def check_prepared_request(
    *,
    prepared,
    call,
    config,
    state,
    view,
    model,
    checks=(),
    estimated_margin=0,
    progress=None,
):
    """Recheck the final projection against trusted inputs before dispatch."""
    from ai_read_harness.context.budget import ContextBudget

    from .stopping import check_request_budget

    validate_state_invariants(state, run_id=call.run.run_id)
    request = prepared.request.model_copy(deep=True)
    caps = model.capabilities(config.model_settings.model)
    limit = config.limits.max_total_tokens
    remaining = None if limit is None else limit - state["reported_tokens"]
    if (
        view.context != call.run
        or state["steps"] + 1 != call.step
        or state["decision"]
        or state["answer"]
        or state["stop_reason"]
        or request.model != config.model_settings.model
        or request.max_output_tokens != config.model_settings.max_output_tokens
        or not same_contracts(
            request.tools, effective_tools(config, view, state, progress)
        )
        or prepared.budget
        != ContextBudget(
            caps.context_window,
            config.model_settings.max_output_tokens,
            remaining,
            estimated_margin,
        )
    ):
        raise ValueError("Request identity or budget changed")
    reason = check_before_model(
        limits=config.limits,
        steps=state["steps"],
        reported_tokens=state["reported_tokens"],
        unknown_usage_steps=state["unknown_usage_steps"],
    )
    if reason:
        return reason
    for check in checks:
        if await check.check(call.run, request.model_copy(deep=True)) is not None:
            raise ValueError("Checks cannot replace requests")
    count = model.count_input_tokens(request.model_copy(deep=True))
    if count != prepared.input_count:
        raise ValueError("Input cost changed")
    return check_request_budget(
        limits=config.limits,
        reported_tokens=state["reported_tokens"],
        request=request,
        capabilities=caps,
        input_count=count,
        estimated_margin=estimated_margin,
    )
