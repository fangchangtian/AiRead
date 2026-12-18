"""The application assembles live services for each execution attempt."""

from dataclasses import dataclass

from ai_read_harness.context.builder import ContextBuilder
from ai_read_harness.models import ModelAdapter
from ai_read_harness.tools.registry import ToolRegistry

from .context import BeforeModelCheck


@dataclass(frozen=True, slots=True, kw_only=True)
class AgentDependencies:
    model: ModelAdapter
    registry: ToolRegistry
    context_builder: ContextBuilder
    checks: tuple[BeforeModelCheck, ...] = ()
