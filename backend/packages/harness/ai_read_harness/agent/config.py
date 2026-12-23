"""Effective Agent configuration, fixed before the first model call."""

import json
from typing import Annotated, Literal

from pydantic import Field, PositiveFloat, PositiveInt, field_validator

from ai_read_harness.checkpoints.exceptions import InvalidCheckpoint
from ai_read_harness.contracts import Contract, Identifier, JSONObject, NonblankText
from ai_read_harness.models.settings import ModelSettings
from ai_read_harness.tools.registry import valid_public_name


class PolicyIdentity(Contract):
    name: Identifier
    version: Identifier
    configuration: JSONObject


DEFAULT_FALLBACK_INSTRUCTIONS = (
    "Tool use has stopped because retrieval made no further progress. "
    "Do not request tools or pretend to read more material. Answer directly "
    "using your own knowledge and the evidence already provided. Clearly "
    "distinguish book evidence from your own knowledge, and never fabricate "
    "quotations, pages, or citations."
)


class AgentLimits(Contract):
    """Count completed model responses, including the final answer and truncated responses."""

    max_steps: PositiveInt
    max_total_tokens: PositiveInt | None = None
    max_parallel_tools: Annotated[int, Field(ge=1, le=3)] = 3
    max_stalled_turns: PositiveInt | None = None


class AgentConfig(Contract):
    name: Identifier
    instructions: NonblankText
    model_settings: ModelSettings
    limits: AgentLimits
    allowed_tools: tuple[str, ...] = ()
    model_timeout_seconds: PositiveFloat
    default_tool_timeout_seconds: PositiveFloat
    fallback_instructions: NonblankText = DEFAULT_FALLBACK_INSTRUCTIONS

    @field_validator("allowed_tools")
    @classmethod
    def normalize_tools(cls, names: tuple[str, ...]) -> tuple[str, ...]:
        if not all(valid_public_name(name) for name in names):
            raise ValueError("Expected public tool names of the form source__name")
        return tuple(sorted(set(names)))


class _Envelope(Contract):
    snapshot_version: Literal[3]
    config: AgentConfig


def config_snapshot(config: AgentConfig) -> JSONObject:
    return _Envelope(snapshot_version=3, config=config).model_dump(mode="json")


def restore_config(snapshot: JSONObject | str | bytes) -> AgentConfig:
    """Require all effective fields, including defaults, when reading persisted JSON."""
    try:
        data = json.loads(snapshot) if isinstance(snapshot, (str, bytes)) else snapshot
        if not isinstance(data, dict) or type(data.get("snapshot_version")) is not int:
            raise ValueError("Invalid snapshot version")
        envelope = _Envelope.model_validate_json(json.dumps(data, allow_nan=False))
        config = envelope.config
        if (
            config.model_fields_set != set(AgentConfig.model_fields)
            or config.model_settings.model_fields_set != set(ModelSettings.model_fields)
            or config.limits.model_fields_set != set(AgentLimits.model_fields)
        ):
            raise ValueError("Incomplete effective configuration")
        return config
    except (TypeError, ValueError) as error:
        raise InvalidCheckpoint("Invalid Agent configuration snapshot") from error
