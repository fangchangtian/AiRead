from typing import Annotated

from pydantic import Field, PositiveInt, model_validator

from ai_read_harness.contracts import Contract, Identifier

from .messages import ModelMessage, ModelTool


class ModelRequest(Contract):
    model: Identifier
    messages: Annotated[tuple[ModelMessage, ...], Field(min_length=1)]
    tools: tuple[ModelTool, ...] = ()
    max_output_tokens: PositiveInt

    @model_validator(mode="after")
    def check_tool_groups(self):
        if len({tool.name for tool in self.tools}) != len(self.tools):
            raise ValueError("Tool names must be unique within a model request")
        pending: set[str] = set()
        for message in self.messages:
            if message.role == "tool":
                if message.tool_call_id not in pending:
                    raise ValueError("Tool result has no matching pending call")
                pending.remove(message.tool_call_id)
            elif pending:
                raise ValueError("Tool results must immediately follow their assistant message")
            else:
                pending.update(call.provider_call_id for call in message.tool_calls)
        if pending:
            raise ValueError("Tool calls must have results before the next model request")
        return self
