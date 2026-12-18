"""Register injected tools and capture the bindings visible to one model turn."""

import re
from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from inspect import iscoroutinefunction
from sys import float_info
from threading import Lock
from types import MappingProxyType
from typing import Protocol

from jsonschema import Draft202012Validator, SchemaError
from jsonschema import ValidationError as SchemaValidationError
from pydantic import ConfigDict, JsonValue, TypeAdapter, ValidationError
from referencing import Registry
from referencing.exceptions import Unresolvable

from ai_read_harness.contracts import JSONObject
from ai_read_harness.exceptions import ToolError
from ai_read_harness.models import ModelTool
from ai_read_harness.run.context import RunContext
from ai_read_harness.tools.contracts import ToolCall
from ai_read_harness.tools.policies import RetryPolicy, ToolEffect

_NAME_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_DRAFT_URI = "https://json-schema.org/draft/2020-12/schema"
_JSON = TypeAdapter(JsonValue, config=ConfigDict(strict=True, allow_inf_nan=False))
_SCHEMA_RESOURCES = Registry()


def valid_public_name(name: str) -> bool:
    source, _, alias = name.partition("__")
    return len(name) <= 64 and all(
        _NAME_PART.fullmatch(part) and "__" not in part for part in (source, alias)
    )


def _valid_timeout(value: float) -> bool:
    return type(value) in (int, float) and 0 < value <= float_info.max


class InvalidToolDefinition(ToolError):
    code = "INVALID_TOOL_DEFINITION"


class DuplicateTool(ToolError):
    code = "DUPLICATE_TOOL"


class ToolNotAvailable(ToolError):
    code = "TOOL_NOT_AVAILABLE"


class ToolSchemaViolation(ToolError):
    code = "TOOL_SCHEMA_VIOLATION"


class ToolHandler(Protocol):
    async def __call__(self, call: ToolCall, context: RunContext, /) -> JsonValue: ...


def _check_schema(schema: JSONObject | bool, field: str) -> None:
    if not isinstance(schema, (dict, bool)):
        raise InvalidToolDefinition(f"{field} must be a JSON Schema object or boolean")
    if isinstance(schema, dict) and schema.get("$schema", _DRAFT_URI) not in (_DRAFT_URI, _DRAFT_URI + "#"):
        raise InvalidToolDefinition(f"{field} must use JSON Schema Draft 2020-12")
    try:
        _JSON.validate_python(schema)
        Draft202012Validator.check_schema(schema)
    except (ValidationError, SchemaError) as error:
        raise InvalidToolDefinition(f"Invalid {field}") from error


def _validate_value(value: JsonValue, schema: JSONObject | bool | None, label: str) -> None:
    try:
        _JSON.validate_python(value)
        if schema is not None:
            Draft202012Validator(schema, registry=_SCHEMA_RESOURCES).validate(value)
    except (ValidationError, SchemaValidationError) as error:
        raise ToolSchemaViolation(f"Invalid tool {label}") from error
    except Unresolvable as error:
        raise InvalidToolDefinition(f"Unresolvable schema reference for tool {label}") from error


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolBinding:
    """An explicit tool alias and a handler supplied by trusted application code."""

    source: str
    name: str
    description: str
    input_schema: JSONObject
    handler: ToolHandler
    output_schema: JSONObject | bool | None = None
    version: str = "1"
    effect: ToolEffect = ToolEffect.UNKNOWN
    retry_policy: RetryPolicy | None = None
    retry_safe: bool | None = None  # Legacy constructor and ToolCall projection.
    timeout_seconds: float | None = None
    context_output_fields: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.effect, ToolEffect):
            raise InvalidToolDefinition("Expected an explicit ToolEffect")
        if self.retry_safe is not None and type(self.retry_safe) is not bool:
            raise InvalidToolDefinition("Tool binding requires a boolean retry policy")
        policy = self.retry_policy
        if policy is None:
            policy = RetryPolicy.SAFE if self.retry_safe else RetryPolicy.NEVER
        if not isinstance(policy, RetryPolicy):
            raise InvalidToolDefinition("Invalid retry policy")
        safe = policy is RetryPolicy.SAFE
        if self.retry_safe is not None and self.retry_safe != safe:
            raise InvalidToolDefinition("Conflicting retry policies")
        object.__setattr__(self, "retry_policy", policy)
        object.__setattr__(self, "retry_safe", safe)

    @property
    def public_name(self) -> str:
        return f"{self.source}__{self.name}"

    def validate_arguments(self, arguments: JSONObject) -> None:
        _validate_value(arguments, self.input_schema, "arguments")

    def validate_output(self, output: JsonValue) -> None:
        _validate_value(output, self.output_schema, "output")


def _copy_binding(binding: ToolBinding) -> ToolBinding:
    return replace(binding, input_schema=deepcopy(binding.input_schema), output_schema=deepcopy(binding.output_schema))


@dataclass(frozen=True, slots=True)
class ToolView:
    """Snapshot for a model turn. Share one view between prompt building and execution."""

    context: RunContext
    _bindings: Mapping[str, ToolBinding]

    def model_tools(self) -> tuple[ModelTool, ...]:
        return tuple(
            ModelTool(name=name, description=binding.description, input_schema=deepcopy(binding.input_schema))
            for name, binding in self._bindings.items()
        )

    def context_output_fields(self) -> dict[str, tuple[str, ...]]:
        return {name: binding.context_output_fields for name, binding in self._bindings.items()
                if binding.context_output_fields}

    def resolve(self, name: str) -> ToolBinding:
        binding = self._bindings.get(name)
        if binding is None:
            raise ToolNotAvailable("Tool is not available in this run")
        return _copy_binding(binding)


class ToolRegistry:
    def __init__(self) -> None:
        self._bindings: dict[str, ToolBinding] = {}
        self._lock = Lock()

    def register(self, *bindings: ToolBinding) -> None:
        """Add a batch of bindings. Publish only after the whole batch is valid."""
        pending: dict[str, ToolBinding] = {}
        for binding in bindings:
            for part in (binding.source, binding.name):
                if not isinstance(part, str) or not _NAME_PART.fullmatch(part) or "__" in part:
                    raise InvalidToolDefinition("Invalid tool source or name")
            name = binding.public_name
            if len(name) > 64:
                raise InvalidToolDefinition("Public tool names must be at most 64 characters")
            if name in pending:
                raise DuplicateTool(f"Tool {name!r} is already registered")
            if not isinstance(binding.description, str) or not binding.description.strip():
                raise InvalidToolDefinition("Tool description is required")
            handler = binding.handler
            if not (iscoroutinefunction(handler) or iscoroutinefunction(getattr(type(handler), "__call__", None))):
                raise InvalidToolDefinition("Tool binding requires an async handler")
            if not isinstance(binding.version, str) or not binding.version.strip():
                raise InvalidToolDefinition("Tool behavior version is required")
            if binding.timeout_seconds is not None and not _valid_timeout(binding.timeout_seconds):
                raise InvalidToolDefinition("Tool timeout must be finite and positive")
            fields = binding.context_output_fields
            if (not isinstance(fields, tuple) or any(not isinstance(field, str) or not field.strip() for field in fields)
                    or len(set(fields)) != len(fields)):
                raise InvalidToolDefinition("Context output fields must be distinct, nonblank names")
            if not isinstance(binding.input_schema, dict) or binding.input_schema.get("type") != "object":
                raise InvalidToolDefinition("Input schema must declare type 'object'")
            _check_schema(binding.input_schema, "input schema")
            if binding.output_schema is not None:
                _check_schema(binding.output_schema, "output schema")
            pending[name] = _copy_binding(binding)
        with self._lock:
            for name in pending:
                if name in self._bindings:
                    raise DuplicateTool(f"Tool {name!r} is already registered")
            self._bindings.update(pending)

    def view(self, context: RunContext, *, allowed_names: Iterable[str]) -> ToolView:
        """Capture an explicit allowlist of public tool names authorized by the host."""
        names = sorted(set(allowed_names))
        with self._lock:
            try:
                visible = {name: self._bindings[name] for name in names}
            except KeyError as error:
                raise ToolNotAvailable(f"Configured tool {error.args[0]!r} is not registered") from error
        return ToolView(context=context, _bindings=MappingProxyType(visible))
