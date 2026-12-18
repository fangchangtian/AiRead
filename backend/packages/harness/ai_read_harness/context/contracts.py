from dataclasses import dataclass
from types import MappingProxyType
from copy import deepcopy
from typing import Generic, Literal, Mapping, TypeVar

from ai_read_harness.models import (
    ModelCapabilities,
    ModelMessage,
    ModelSettings,
    ModelTool,
)
from ai_read_harness.run.context import RunContext

from .inputs import InitialContext

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class ToolInteraction:
    step: int
    decision_id: str
    messages: tuple[ModelMessage, ...]
    call_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class ContextCall:
    run: RunContext
    step: int
    task: str
    system_instructions: str
    task_instructions: str | None
    initial_context: InitialContext
    interactions: tuple[ToolInteraction, ...]
    model_settings: ModelSettings
    capabilities: ModelCapabilities
    tools: tuple[ModelTool, ...]
    tool_output_fields: Mapping[str, tuple[str, ...]]
    remaining_agent_tokens: int | None

    def __post_init__(self):
        if (
            self.step < 1
            or not self.task.strip()
            or not self.system_instructions.strip()
            or (
                self.task_instructions is not None
                and not self.task_instructions.strip()
            )
        ):
            raise ValueError("Invalid model call input")
        if self.remaining_agent_tokens is not None and self.remaining_agent_tokens < 0:
            raise ValueError("Invalid remaining budget")
        names = {tool.name for tool in self.tools}
        if len(names) != len(self.tools) or not set(self.tool_output_fields) <= names:
            raise ValueError("Invalid authorized tool projection")
        object.__setattr__(self, "tools", deepcopy(tuple(self.tools)))
        object.__setattr__(self, "interactions", deepcopy(tuple(self.interactions)))
        object.__setattr__(
            self,
            "tool_output_fields",
            MappingProxyType({k: tuple(v) for k, v in self.tool_output_fields.items()}),
        )


@dataclass(frozen=True, slots=True)
class ContextCandidate(Generic[T]):
    candidate_id: str
    kind: str
    source_id: str
    order: int
    payload: T
    group_id: str | None = None
    version: str | None = None


@dataclass(frozen=True, slots=True)
class ProviderReport:
    name: str
    status: Literal[
        "available", "empty", "skipped", "unavailable", "timed_out", "failed"
    ]
    count: int
    elapsed_ms: float
    reason: str | None = None
