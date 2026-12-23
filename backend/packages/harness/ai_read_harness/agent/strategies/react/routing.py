"""Pure routing immediately after a model update."""

from langgraph.graph import END
from langgraph.types import Send

from ai_read_harness.agent.config import AgentLimits
from ai_read_harness.agent.state import AgentState, TurnToolResult, result_delta
from ai_read_harness.agent.stopping import check_before_model
from ai_read_harness.checkpoints import InvalidCheckpoint
from ai_read_harness.contracts import canonical_json

from .nodes.tool_node import ToolTask


def route_model(state: AgentState) -> str | list[Send]:
    answer, reason, decision = state["answer"], state["stop_reason"], state["decision"]
    if (
        state["current_results"]
        or sum(x is not None for x in (answer, reason, decision)) != 1
    ):
        raise InvalidCheckpoint("Expected exactly one fresh model outcome")
    if answer is not None and (not answer.strip() or not state["steps"]):
        raise InvalidCheckpoint("Invalid model answer")
    if decision is None:
        return END
    if not state["steps"] or not decision.message.tool_calls:
        raise InvalidCheckpoint("Invalid tool decision")
    return [
        Send(
            "tool",
            ToolTask(
                step=state["steps"],
                decision_id=decision.decision_id,
                index=i,
                call=call,
            ),
        )
        for i, call in enumerate(decision.message.tool_calls)
    ]


def validate_position(
    state: AgentState, routes: set[str], sends: list[Send], limits: AgentLimits
) -> None:
    """Compare persisted scheduling data with the freshly authorized decision."""
    decision = state["decision"]
    results = state["current_results"]
    if state["answer"] is not None or state["stop_reason"] is not None:
        return
    if decision is None:
        if (
            routes != {"branch:to:model"}
            or sends
            or len(state["committed_turns"]) != state["steps"]
        ):
            raise InvalidCheckpoint("Expected model position")
        return
    if len(state["committed_turns"]) + 1 != state["steps"] or check_before_model(
        limits=limits,
        steps=state["steps"],
        reported_tokens=state["reported_tokens"],
        unknown_usage_steps=state["unknown_usage_steps"],
    ):
        raise InvalidCheckpoint("Tool position exceeds model limits")
    if results:
        if (
            sends
            or routes != {"branch:to:commit_turn"}
            or len(results) != len(decision.message.tool_calls)
        ):
            raise InvalidCheckpoint("Expected complete turn")
        for result in results.values():
            if canonical_json(result.arguments) != canonical_json(
                decision.message.tool_calls[result.index].arguments
            ):
                raise InvalidCheckpoint("Tool arguments changed")
        return
    expected = route_model(state)
    if routes or not isinstance(expected, list) or sends != expected:
        raise InvalidCheckpoint("Tool tasks disagree with model decision")
    for actual, wanted in zip(sends, expected, strict=True):
        if (
            type(actual.arg["index"]) is not int
            or type(actual.arg["step"]) is not int
            or canonical_json(actual.arg["call"].arguments)
            != canonical_json(wanted.arg["call"].arguments)
        ):
            raise InvalidCheckpoint("Tool task changed")


def validate_branch(
    state: AgentState, run_id: str, packet: Send, writes: list[tuple[str, object]]
) -> None:
    if (
        len(writes) != 2
        or writes[0][0] != "current_results"
        or writes[1] != ("branch:to:commit_turn", None)
    ):
        raise InvalidCheckpoint("Unexpected tool branch writes")
    results = writes[0][1]
    if not isinstance(results, dict) or len(results) != 1:
        raise InvalidCheckpoint("Invalid pending branch result")
    key, item = next(iter(results.items()))
    if not isinstance(item, TurnToolResult) or item.call_id != key:
        raise InvalidCheckpoint("Invalid pending tool identity")
    result_delta(state, item, run_id=run_id, decision_id=packet.arg["decision_id"])
    if packet.arg["index"] != item.index or canonical_json(
        item.arguments
    ) != canonical_json(packet.arg["call"].arguments):
        raise InvalidCheckpoint("Pending result belongs to a different tool task")
