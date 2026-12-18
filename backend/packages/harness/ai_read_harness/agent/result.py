"""Public Agent outcomes derived from the committed state."""

from typing import Self

from pydantic import field_validator, model_validator

from ai_read_harness.contracts import Contract, Identifier, NonnegativeInt

from .state import AgentState, validate_terminal_state, validate_usage_counts
from .stopping import AgentStopReason


class AgentUsage(Contract):
    steps: NonnegativeInt
    reported_tokens: NonnegativeInt
    unknown_usage_steps: NonnegativeInt

    @model_validator(mode="after")
    def check_counts(self) -> Self:
        validate_usage_counts(
            self.steps, self.reported_tokens, self.unknown_usage_steps
        )
        return self

    @property
    def total_tokens(self) -> int | None:
        return None if self.unknown_usage_steps else self.reported_tokens


class AgentCompleted(Contract):
    answer: str
    usage: AgentUsage

    @field_validator("answer")
    @classmethod
    def check_answer(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("A completed Agent requires nonblank text")
        return value

    @model_validator(mode="after")
    def check_step(self) -> Self:
        if not self.usage.steps:
            raise ValueError("A completed Agent requires a model response")
        return self


class AgentStopped(Contract):
    reason: AgentStopReason
    usage: AgentUsage


AgentResult = AgentCompleted | AgentStopped


def usage_from_state(state: AgentState) -> AgentUsage:
    return AgentUsage(
        steps=state["steps"],
        reported_tokens=state["reported_tokens"],
        unknown_usage_steps=state["unknown_usage_steps"],
    )


def result_from_state(state: AgentState, *, run_id: Identifier) -> AgentResult:
    validate_terminal_state(state, run_id=run_id)
    usage = usage_from_state(state)
    if state["stop_reason"] is not None:
        return AgentStopped(reason=state["stop_reason"], usage=usage)
    answer = state["answer"]
    assert answer is not None  # Guaranteed by validate_terminal_state.
    return AgentCompleted(answer=answer, usage=usage)
