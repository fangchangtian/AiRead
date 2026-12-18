from typing import Literal

from pydantic import model_validator

from ai_read_harness.contracts import Contract, Identifier, JSONObject


class ModelTool(Contract):
    """The public name and schema shown to the model for a callable tool."""

    name: Identifier
    description: str
    input_schema: JSONObject


class ModelToolCall(Contract):
    """Provider ID for wire replay. Runtime checkpoints use a separate step-scoped ID."""

    provider_call_id: Identifier
    name: Identifier
    arguments: JSONObject


class ModelMessage(Contract):
    role: Literal["system", "user", "assistant", "tool"]
    content: str | None = None
    tool_calls: tuple[ModelToolCall, ...] = ()
    tool_call_id: Identifier | None = None

    @model_validator(mode="after")
    def check_role(self):
        if (self.role == "tool") != (self.tool_call_id is not None):
            raise ValueError("Only tool results must carry the provider call ID")
        if self.tool_calls and self.role != "assistant":
            raise ValueError("Only assistant messages may declare tool calls")
        if self.content is None and not self.tool_calls:
            raise ValueError("Message content is required unless it declares tool calls")
        ids = {call.provider_call_id for call in self.tool_calls}
        if len(ids) != len(self.tool_calls):
            raise ValueError("Tool call IDs must be unique within an assistant message")
        return self
