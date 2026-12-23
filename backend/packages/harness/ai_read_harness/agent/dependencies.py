"""The application assembles live services for each execution attempt."""

from dataclasses import dataclass

from ai_read_harness.context.builder import ContextBuilder
from ai_read_harness.models import ModelAdapter
from ai_read_harness.tools.registry import ToolRegistry

from .context import BeforeModelCheck
from .progress import ProgressPolicy
from .receipts import RequestReceipts


@dataclass(frozen=True, slots=True, kw_only=True)
class AgentDependencies:
    model: ModelAdapter
    registry: ToolRegistry
    context_builder: ContextBuilder
    checks: tuple[BeforeModelCheck, ...] = ()
    receipts: RequestReceipts | None = None
    progress: ProgressPolicy | None = None

    def __post_init__(self) -> None:
        # Capture the order even if the host supplied a mutable collection.
        object.__setattr__(self, "checks", tuple(self.checks))
