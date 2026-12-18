"""Attempt-bound execution handles. Import explicitly to opt into Agent support."""

from collections.abc import Callable
from dataclasses import dataclass, field

from ai_read_harness.agent.config import AgentConfig
from ai_read_harness.agent.execution import ToolExecutionRequest
from ai_read_harness.models import ModelAdapter, ModelRequest, ModelResponse
from ai_read_harness.run.context import RunContext
from ai_read_harness.tools import ToolExecutor, ToolResult
from ai_read_harness.tools.repository import (
    ToolExecutionRepository,
    ToolRepositoryBinder,
)
from ai_read_harness.workflows.context import WorkflowContext

from .context import _Dispatch, _resolve_dispatch
from .model_execution import invoke_model
from .runtime import Runtime
from .tool_execution import execute_tool


@dataclass(frozen=True, slots=True, kw_only=True)
class RuntimeAgentExecution:
    """Attempt-bound model and tool execution handle."""

    _dispatch: _Dispatch = field(repr=False)
    _max_parallel_tools: int = field(repr=False)
    _allowed_tools: frozenset[str] = field(repr=False)
    _tool_repository: ToolExecutionRepository | None = field(repr=False)

    @property
    def context(self) -> RunContext:
        return self._dispatch.context.run_context

    def _check_local_active(self) -> None:
        self._dispatch.require_current().check_local_active()

    async def ensure_active(self) -> None:
        control = self._dispatch.require_current()
        await control.ensure_active()
        self._check_local_active()

    async def invoke_model(
        self,
        model: ModelAdapter,
        request: ModelRequest,
        *,
        timeout_seconds: float,
        on_text: Callable[[str], None] | None = None,
    ) -> ModelResponse:
        await self.ensure_active()
        response = await invoke_model(
            self._dispatch,
            model,
            request,
            timeout_seconds=timeout_seconds,
            on_text=on_text,
        )
        await self.ensure_active()
        return response

    async def execute_tool(
        self, executor: ToolExecutor, request: ToolExecutionRequest
    ) -> ToolResult:
        await self.ensure_active()
        result = await execute_tool(
            self._dispatch,
            executor,
            request,
            repository=self._tool_repository,
            allowed_tools=self._allowed_tools,
            limit=self._max_parallel_tools,
        )
        await self.ensure_active()
        return result


class AgentExecutionFactory:
    """Host-provided factory for one Runtime, reusable across its Workflows."""

    def __init__(self, *, runtime: Runtime) -> None:
        self._issuer = runtime._issuer

    async def create(
        self, *, context: WorkflowContext, config: AgentConfig
    ) -> RuntimeAgentExecution:
        dispatch = _resolve_dispatch(self._issuer, context)
        control = dispatch.require_current()
        await control.ensure_active()
        dispatch.require_current().check_local_active()
        limit = config.limits.max_parallel_tools
        tools = None
        if isinstance(control.repository, ToolRepositoryBinder):
            tools = await control.repository.bind_tools(
                control.owner, max_parallel_tools=limit
            )
            dispatch.require_current().check_local_active()
        return RuntimeAgentExecution(
            _dispatch=dispatch,
            _max_parallel_tools=limit,
            _tool_repository=tools,
            _allowed_tools=frozenset(config.allowed_tools),
        )
