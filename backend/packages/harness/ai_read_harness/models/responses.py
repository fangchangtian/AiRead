from enum import StrEnum

from pydantic import model_validator

from ai_read_harness.contracts import Contract

from .messages import ModelMessage
from .usage import ModelUsage


class FinishReason(StrEnum):
    STOP = "stop"
    TOOL_CALLS = "tool_calls"
    LENGTH = "length"


class ModelResponse(Contract):
    finish_reason: FinishReason
    message: ModelMessage
    usage: ModelUsage | None = None

    @model_validator(mode="after")
    def check_message(self):
        if self.message.role != "assistant":
            raise ValueError("A model response must contain an assistant message")
        if (self.finish_reason is FinishReason.TOOL_CALLS) != bool(self.message.tool_calls):
            raise ValueError("Only a tool_calls finish may contain executable calls")
        if self.finish_reason is FinishReason.STOP and not (self.message.content or "").strip():
            raise ValueError("A normal stop must contain a text answer")
        return self
