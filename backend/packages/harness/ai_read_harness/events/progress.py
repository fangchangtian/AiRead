"""Small, payload-free observations. Sequence numbers belong to one Attempt."""

from enum import StrEnum
from typing import Literal, Self

from pydantic import AwareDatetime, NonNegativeFloat, PositiveInt, model_validator

from ai_read_harness.contracts import Contract, Identifier, NonnegativeInt


class AgentPhase(StrEnum):
    PREPARING = "preparing"
    RESTORING = "restoring"
    BUILDING_CONTEXT = "building_context"
    INVOKING_MODEL = "invoking_model"
    EXECUTING_TOOLS = "executing_tools"
    COMMITTING_TURN = "committing_turn"
    FINALIZING = "finalizing"


EventType = Literal[
    "attempt_started",
    "attempt_finished",
    "run_finalized",
    "agent_started",
    "agent_restoring",
    "agent_restored",
    "agent_finalizing",
    "agent_completed",
    "agent_stopped",
    "agent_failed",
    "agent_interrupted",
    "context_started",
    "context_completed",
    "context_rejected",
    "model_started",
    "model_completed",
    "model_failed",
    "model_interrupted",
    "tool_waiting",
    "tool_started",
    "tool_completed",
    "tool_failed",
    "tool_reused",
    "tool_reconciling",
    "tool_unknown",
    "turn_committing",
    "turn_committed",
]

_PHASES = {
    "agent_started": AgentPhase.PREPARING,
    "agent_restoring": AgentPhase.RESTORING,
    "agent_restored": AgentPhase.RESTORING,
    "agent_finalizing": AgentPhase.FINALIZING,
    "context": AgentPhase.BUILDING_CONTEXT,
    "model": AgentPhase.INVOKING_MODEL,
    "tool": AgentPhase.EXECUTING_TOOLS,
    "turn": AgentPhase.COMMITTING_TURN,
}


class ProgressEvent(Contract):
    run_id: Identifier
    attempt: PositiveInt
    sequence: PositiveInt
    occurred_at: AwareDatetime
    event_type: EventType
    elapsed_ms: NonNegativeFloat | None = None
    step: PositiveInt | None = None
    decision_id: Identifier | None = None
    call_id: Identifier | None = None
    tool_name: Identifier | None = None
    attempt_no: PositiveInt | None = None
    steps: NonnegativeInt | None = None
    reported_tokens: NonnegativeInt | None = None
    unknown_usage_steps: NonnegativeInt | None = None
    stop_reason: Identifier | None = None
    outcome: (
        Literal[
            "completed",
            "failed",
            "cancelled",
            "timed_out",
            "interrupted",
            "ownership_lost",
            "unconfirmed",
        ]
        | None
    ) = None

    @property
    def phase(self) -> AgentPhase | None:
        return _PHASES.get(self.event_type) or _PHASES.get(
            self.event_type.partition("_")[0]
        )

    @model_validator(mode="after")
    def check_event(self) -> Self:
        if self.event_type.startswith("tool_") and not self.call_id:
            raise ValueError("Tool observations require a logical call ID")
        if self.event_type == "agent_stopped" and not self.stop_reason:
            raise ValueError("Missing Agent stop reason")
        if self.event_type == "run_finalized" and self.outcome not in (
            "completed",
            "failed",
            "cancelled",
            "timed_out",
        ):
            raise ValueError("Expected a confirmed terminal outcome")
        return self
