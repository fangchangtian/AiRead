import json

from pydantic import Field, JsonValue, model_serializer

from ai_read_harness.contracts import Contract, JSONObject


class ToolCall(Contract):
    call_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=128)
    arguments: JSONObject = Field(default_factory=dict)
    retry_safe: bool = False

    def same_intent(self, other: "ToolCall") -> bool:
        # JSON object key order is immaterial, but False and 0 are distinct values.
        return (
            (self.call_id, self.name, self.retry_safe) == (other.call_id, other.name, other.retry_safe)
            and json.dumps(self.arguments, sort_keys=True) == json.dumps(other.arguments, sort_keys=True)
        )


class ToolResult(Contract):
    call: ToolCall
    output: JsonValue
    error_code: str | None = None

    @model_serializer(mode="wrap")
    def serialize_result(self, serialize):
        result = serialize(self)
        if self.error_code is None:
            result.pop("error_code", None)
        return result
