"""Agent state contracts and pure updates. Scheduling and storage belong to the caller."""

import json
from hashlib import sha256
from typing import Annotated

from langgraph.types import Overwrite
from pydantic import ConfigDict, Field, TypeAdapter, model_validator, with_config
from typing_extensions import TypedDict

from ai_read_harness.checkpoints.exceptions import InvalidCheckpoint, RecoveryIncompatible
from ai_read_harness.contracts import Contract, Identifier, JSONObject, NonnegativeInt, canonical_json, same_contracts
from ai_read_harness.models import ModelMessage, ModelTool
from ai_read_harness.tools.identity import tool_execution_id

from .stopping import AgentStopReason

SCHEMA_VERSION = 3
_RUN_ID = TypeAdapter(Identifier)


def _validate_run_id(run_id: Identifier) -> None:
    try:
        _RUN_ID.validate_python(run_id, strict=True)
    except ValueError as error:
        raise InvalidCheckpoint("Invalid owning Run") from error


def input_fingerprint(identity: JSONObject | Contract) -> str:
    """Hash the caller's stable input/config snapshot, excluding attempt-specific data."""
    if isinstance(identity, Contract):
        identity = identity.model_dump(mode="json")
    return sha256(canonical_json(identity).encode()).hexdigest()


class ModelDecision(Contract):
    decision_id: Identifier
    message: ModelMessage
    available_tools: tuple[ModelTool, ...]

    @model_validator(mode="after")
    def check_calls(self):
        if self.message.role != "assistant" or not self.message.tool_calls:
            raise ValueError("A pending decision requires assistant tool calls")
        return self


class TurnToolResult(Contract):
    call_id: Identifier
    index: NonnegativeInt
    arguments: JSONObject
    payload: JSONObject

    @model_validator(mode="after")
    def check_payload(self):
        if set(self.payload) == {"output"}:
            return self
        code = self.payload.get("error_code")
        if (
            set(self.payload) != {"error_code"}
            or not isinstance(code, str)
            or not code.strip()
        ):
            raise ValueError("Expected only output or a nonempty error_code")
        return self


class CommittedToolTurn(Contract):
    step: Annotated[int, Field(gt=0)]
    decision_id: Identifier
    assistant: ModelMessage
    results: Annotated[tuple[TurnToolResult, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def complete(self):
        if (
            self.assistant.role != "assistant"
            or len(self.results) != len(self.assistant.tool_calls)
            or any(r.index != i for i, r in enumerate(self.results))
        ):
            raise ValueError("Incomplete or unordered tool turn")
        return self


ToolResults = dict[str, TurnToolResult]


def merge_tool_results(left: ToolResults, right: ToolResults) -> ToolResults:
    """Merge independent writes. Empty updates do not reset the channel."""
    merged = left.copy()
    for key, result in right.items():
        if key != result.call_id:
            raise InvalidCheckpoint("Tool result key differs from its call ID")
        if key in merged:
            # Python equality treats false and 0 as equal. JSON replay must distinguish them.
            if not same_contracts((merged[key],), (result,)):
                raise InvalidCheckpoint("Conflicting results for the same tool call")
        else:
            merged[key] = result
    return merged


@with_config(ConfigDict(strict=True, extra="forbid", allow_inf_nan=False))
class AgentState(TypedDict):
    schema_version: int
    input_fingerprint: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    committed_turns: list[CommittedToolTurn]
    decision: ModelDecision | None
    current_results: Annotated[ToolResults, merge_tool_results]
    steps: NonnegativeInt
    reported_tokens: NonnegativeInt
    unknown_usage_steps: NonnegativeInt
    answer: str | None
    stop_reason: AgentStopReason | None


_STATE = TypeAdapter(AgentState)


def initial_state(identity: JSONObject | Contract) -> AgentState:
    return _STATE.validate_python(
        {
            "schema_version": SCHEMA_VERSION,
            "input_fingerprint": input_fingerprint(identity),
            "committed_turns": [],
            "decision": None,
            "current_results": {},
            "steps": 0,
            "reported_tokens": 0,
            "unknown_usage_steps": 0,
            "answer": None,
            "stop_reason": None,
        }
    )


def _check_result(
    state: AgentState, run_id: Identifier, key: str, result: TurnToolResult
) -> None:
    decision = state["decision"]
    if decision is None or result.index >= len(decision.message.tool_calls):
        raise InvalidCheckpoint("Tool result outside the pending decision")
    if key != result.call_id or key != tool_execution_id(
        run_id, state["steps"], result.index
    ):
        raise InvalidCheckpoint("Tool result does not belong to this Run and step")


def result_delta(
    state: AgentState, result: TurnToolResult, *, run_id: Identifier, decision_id: str
) -> ToolResults:
    """Validate a worker's decision against the current state before merging its delta."""
    decision = state["decision"]
    if decision is None or decision.decision_id != decision_id:
        raise InvalidCheckpoint("Stale tool decision")
    _validate_run_id(run_id)
    _check_result(state, run_id, result.call_id, result)
    return {result.call_id: result}


def dump_state(state: AgentState) -> bytes:
    return _STATE.dump_json(state, warnings="error")


def restore_state(
    snapshot: bytes | str | dict, *, run_id: Identifier, identity: JSONObject | Contract,
    stored_identity: JSONObject | Contract | None = None,
    expected_tools: tuple[ModelTool, ...] | None = None,
) -> AgentState:
    """Bind a snapshot to trusted inputs before resuming.

    The host supplies stored_identity from independent verified metadata when available.
    A pending decision requires expected_tools from the current authorized ToolView,
    never from the snapshot being checked.
    """
    try:
        if isinstance(snapshot, dict):
            # Keep unknown keys visible to extra="forbid", including on raw JSON dictionaries.
            snapshot = json.dumps(
                snapshot, allow_nan=False, default=Contract.model_dump
            )
        state = _STATE.validate_json(snapshot)
    except (ValueError, TypeError, AttributeError) as error:
        raise InvalidCheckpoint("Invalid AgentState data") from error
    _check_invariants(state, run_id=run_id)
    current = input_fingerprint(identity)
    original = current if stored_identity is None else input_fingerprint(stored_identity)
    if state["input_fingerprint"] != original:
        raise InvalidCheckpoint("Agent fingerprint does not match trusted identity")
    if original != current:
        raise RecoveryIncompatible("Agent execution identity changed")
    decision = state["decision"]
    if decision is not None and (
        expected_tools is None or not same_contracts(decision.available_tools, expected_tools)
    ):
        raise InvalidCheckpoint("Pending tools do not match the authorized tool view")
    return state


def validate_usage_counts(
    steps: int, reported_tokens: int, unknown_usage_steps: int
) -> None:
    if unknown_usage_steps > steps:
        raise ValueError("Unknown usage count exceeds model steps")
    if not steps and reported_tokens:
        raise ValueError("Cannot report token usage before the first response")


def validate_state_invariants(state: AgentState, *, run_id: Identifier) -> None:
    """Validate live graph data. A partial turn with results also requires its owning Run."""
    try:
        validated = _STATE.validate_python(state)
    except ValueError as error:
        raise InvalidCheckpoint("Invalid AgentState data") from error
    _check_invariants(validated, run_id=run_id)


def _check_invariants(state: AgentState, *, run_id: Identifier) -> None:
    _validate_run_id(run_id)
    if state["schema_version"] != SCHEMA_VERSION:
        raise InvalidCheckpoint("Unsupported Agent schema")
    try:
        validate_usage_counts(
            state["steps"], state["reported_tokens"], state["unknown_usage_steps"]
        )
    except ValueError as error:
        raise InvalidCheckpoint(str(error)) from error
    if state["answer"] is not None and state["stop_reason"] is not None:
        raise InvalidCheckpoint("Answer and stop reason are mutually exclusive")
    if state["answer"] is not None and (
        not state["steps"] or not state["answer"].strip()
    ):
        raise InvalidCheckpoint(
            "An answer requires a completed model step and nonblank text"
        )
    decision = state["decision"]
    if decision is not None and (
        not state["steps"] or state["answer"] is not None or state["stop_reason"]
    ):
        raise InvalidCheckpoint("Pending decision requires an active model step")
    previous = 0
    seen = set()
    for turn in state["committed_turns"]:
        if not previous < turn.step <= state["steps"] or turn.decision_id in seen:
            raise InvalidCheckpoint("Invalid committed decision sequence")
        for i, r in enumerate(turn.results):
            if r.call_id != tool_execution_id(run_id, turn.step, i):
                raise InvalidCheckpoint(
                    "Committed result belongs to another Run or step"
                )
        previous = turn.step
        seen.add(turn.decision_id)
    if (decision or state["answer"]) and previous >= state["steps"]:
        raise InvalidCheckpoint("New response must follow committed turns")
    if decision and decision.decision_id in seen:
        raise InvalidCheckpoint("Reused decision")
    if state["current_results"] and decision is None:
        raise InvalidCheckpoint("Tool results require a pending decision")
    for key, result in state["current_results"].items():
        _check_result(state, run_id, key, result)


def validate_terminal_state(state: AgentState, *, run_id: Identifier) -> None:
    """Validate an in-memory terminal snapshot before exposing a public result."""
    validate_state_invariants(state, run_id=run_id)
    if state["answer"] is None and state["stop_reason"] is None:
        raise InvalidCheckpoint("Agent has not reached a terminal state")


class TurnCommit(TypedDict):
    committed_turns: list[CommittedToolTurn]
    decision: None
    current_results: Overwrite


def commit_turn_update(state: AgentState, *, run_id: Identifier) -> TurnCommit:
    """Build one atomic update after all writers finish. Never append a partial turn."""
    decision = state["decision"]
    results = state["current_results"]
    if decision is None or len(results) != len(decision.message.tool_calls):
        raise InvalidCheckpoint("Expected a complete pending turn")
    validate_state_invariants(state, run_id=run_id)
    turn = CommittedToolTurn(
        step=state["steps"],
        decision_id=decision.decision_id,
        assistant=decision.message,
        results=tuple(sorted(results.values(), key=lambda r: r.index)),
    ).model_copy(deep=True)
    return {
        "committed_turns": [*state["committed_turns"], turn],
        "decision": None,
        "current_results": Overwrite({}),
    }
