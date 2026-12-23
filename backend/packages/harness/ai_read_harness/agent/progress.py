"""Detect stalled tool progress and decide when to force a final answer."""

from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from ai_read_harness.contracts import JSONObject, canonical_json

from .config import AgentLimits, PolicyIdentity

if TYPE_CHECKING:
    from .state import AgentState


class DegradeReason(StrEnum):
    NO_PROGRESS = "NO_PROGRESS"
    STEP_GUARD = "STEP_GUARD"


class ProgressPolicy(Protocol):
    @property
    def identity(self) -> PolicyIdentity: ...

    def evidence_keys(
        self,
        *,
        tool: str,
        arguments: JSONObject,
        payload: JSONObject,
    ) -> frozenset[str]: ...


def stalled_turns(state: "AgentState", policy: ProgressPolicy | None) -> int:
    """Count trailing committed turns that added no new evidence."""
    if policy is None:
        return 0
    seen_calls: set[tuple[str, str]] = set()
    seen_evidence: set[str] = set()
    stalled = 0
    for turn in state["committed_turns"]:
        progressed = False
        for call, result in zip(turn.assistant.tool_calls, turn.results, strict=True):
            fingerprint = (call.name, canonical_json(call.arguments))
            duplicate = fingerprint in seen_calls
            seen_calls.add(fingerprint)
            keys = frozenset(
                policy.evidence_keys(
                    tool=call.name,
                    arguments=call.arguments,
                    payload=result.payload,
                )
            )
            novel = keys - seen_evidence
            seen_evidence.update(keys)
            if not duplicate and novel:
                progressed = True
        stalled = 0 if progressed else stalled + 1
    return stalled


def degradation_reason(
    state: "AgentState",
    limits: AgentLimits,
    policy: ProgressPolicy | None,
) -> DegradeReason | None:
    """Return why tools must be withdrawn before the next model request."""
    if policy is None:
        return None
    if (
        limits.max_stalled_turns is not None
        and stalled_turns(state, policy) >= limits.max_stalled_turns
    ):
        return DegradeReason.NO_PROGRESS
    if state["steps"] >= limits.max_steps - 1:
        return DegradeReason.STEP_GUARD
    return None
