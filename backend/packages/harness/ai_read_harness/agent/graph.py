"""Graph construction and live dependencies. Neither belongs in AgentState."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from langgraph.graph import StateGraph
from langgraph.types import Send

from ai_read_harness.context.recovery import MaterialRecovery
from ai_read_harness.tools import ToolExecution, ToolExecutor, ToolView

from .config import AgentConfig, AgentLimits
from .dependencies import AgentDependencies
from .execution import AgentExecution
from .identity import GraphIdentity
from .input import AgentInput
from .state import AgentState

ReadTools = Callable[[tuple[str, ...]], Awaitable[dict[str, ToolExecution]]]


@dataclass(frozen=True, slots=True, kw_only=True)
class GraphDefinition:
    """Build a fresh, uncompiled graph for each invocation."""

    identity: GraphIdentity
    build: Callable[[], StateGraph]
    validate_tools: (
        Callable[[AgentState, ToolExecutor, ReadTools], Awaitable[None]] | None
    ) = None
    validate_branch: (
        Callable[[AgentState, str, Send, list[tuple[str, object]]], None] | None
    ) = None
    validate_position: (
        Callable[[AgentState, set[str], list[Send], AgentLimits], None] | None
    ) = None


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class AgentRuntimeContext:
    input: AgentInput
    config: AgentConfig
    dependencies: AgentDependencies
    execution: AgentExecution
    tool_view: ToolView
    tool_executor: ToolExecutor
    materials: MaterialRecovery
    begin_model: Callable[[], Awaitable[None]]
    on_text: Callable[[str], None] | None
