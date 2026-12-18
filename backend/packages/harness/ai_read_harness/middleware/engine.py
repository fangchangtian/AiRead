"""Asynchronous invocation policies and synchronous, isolated observations.

二、数据模型
这些类负责给中间件提供执行过程中需要的信息。
类	作用
MiddlewareRejected	表示中间件拒绝执行
StepContext	保存 Run 上下文和当前执行步数
ToolInvocation	保存工具名称、调用 ID 等信息
Failure	封装异常类型和错误码
CallObservation	封装模型或工具的执行结果、异常
AgentUsage	保存执行步数和 Token 使用统计
RunObservation	记录当前 Attempt 的执行观察

三、五个核心函数
函数	职责
invoke_model()	执行模型前置中间件、调用模型、执行后置观察器
invoke_tool()	执行工具前置中间件、调用工具、执行后置观察器
finish_run()	触发 Run 结束观察器
_observe_call()	统一捕获调用结果和异常，并通知观察器
_observe()	依次执行观察器，实现数据隔离和异常隔离"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from typing import Generic, Literal, TypeVar

from ai_read_harness.agent.result import AgentUsage
from ai_read_harness.tools.contracts import ToolResult
from ai_read_harness.contracts import JSONObject
from ai_read_harness.exceptions import ExecutionError
from ai_read_harness.models.exceptions import InvalidModelRequest
from ai_read_harness.models import ModelRequest, ModelResponse, ModelToolCall
from ai_read_harness.run.context import RunContext

logger = logging.getLogger(__name__)


class MiddlewareRejected(ExecutionError):
    code = "MIDDLEWARE_REJECTED"


@dataclass(frozen=True, slots=True)
class StepContext:
    run: RunContext
    step: int


@dataclass(frozen=True, slots=True)
class ToolInvocation:
    step: StepContext
    call_id: str
    provider_call_id: str
    name: str


@dataclass(frozen=True, slots=True)
class Failure:
    kind: str
    code: str | None = None

    @classmethod
    def from_error(cls, error: BaseException) -> "Failure":
        return cls(type(error).__name__, getattr(error, "code", None))


C = TypeVar("C", StepContext, ToolInvocation)
R = TypeVar("R", ModelResponse, ToolResult)
E = TypeVar("E")


@dataclass(frozen=True, slots=True)
class CallObservation(Generic[C, R]):
    context: C
    result: R | None = None
    error: Failure | None = None


@dataclass(frozen=True, slots=True)
class RunObservation:
    context: RunContext
    outcome: Literal["completed", "rejected", "failed", "timed_out", "cancelled", "ownership_lost"]
    result: JSONObject | None = None
    usage: AgentUsage | None = None
    error: Failure | None = None


@dataclass(frozen=True, slots=True)
class MiddlewareEngine:
    """Run policies in registration order, and observers in reverse order."""

    before_model: tuple[Callable[[StepContext, ModelRequest], Awaitable[ModelRequest]], ...] = ()
    after_model: tuple[Callable[[CallObservation[StepContext, ModelResponse]], None], ...] = ()
    before_tool: tuple[Callable[[ToolInvocation, ModelToolCall], Awaitable[JSONObject]], ...] = ()
    after_tool: tuple[Callable[[CallObservation[ToolInvocation, ToolResult]], None], ...] = ()
    run_finished: tuple[Callable[[RunObservation], None], ...] = ()

    async def invoke_model(
        self, step: StepContext, request: ModelRequest, invoke: Callable[[ModelRequest], Awaitable[ModelResponse]],
        *, legacy: Callable[[RunContext, ModelRequest], Awaitable[ModelRequest]] | None = None,
    ) -> ModelResponse:
        async def dispatch() -> ModelResponse:
            current = request
            if legacy is not None:
                current = await legacy(step.run, current.model_copy(deep=True))
            for policy in self.before_model:
                if not isinstance(current, ModelRequest):
                    raise InvalidModelRequest("Model middleware must return a ModelRequest")
                current = await policy(step, current.model_copy(deep=True))
            if not isinstance(current, ModelRequest):
                raise InvalidModelRequest("Model middleware must return a ModelRequest")
            return await invoke(current)

        return await self._observe_call(step, dispatch, self.after_model)

    async def invoke_tool(
        self, invocation: ToolInvocation, call: ModelToolCall, invoke: Callable[[JSONObject], Awaitable[ToolResult]],
        *, legacy: Callable[[RunContext, ModelToolCall], Awaitable[JSONObject]] | None = None,
        pending: JSONObject | None = None,
    ) -> ToolResult:
        async def dispatch() -> ToolResult:
            if pending is not None:
                return await invoke(pending)
            arguments = call.arguments
            if legacy is not None:
                arguments = await legacy(invocation.step.run, call.model_copy(deep=True))
            for policy in self.before_tool:
                candidate = call.model_copy(update={"arguments": deepcopy(arguments)})
                arguments = await policy(invocation, candidate)
            return await invoke(arguments)

        return await self._observe_call(invocation, dispatch, self.after_tool)

    def finish_run(self, event: RunObservation) -> None:
        self._observe(event, self.run_finished)

    @classmethod
    async def _observe_call(
        cls, context: C, dispatch: Callable[[], Awaitable[R]],
        observers: tuple[Callable[[CallObservation[C, R]], None], ...],
    ) -> R:
        if not observers:
            return await dispatch()
        try:
            result = await dispatch()
        except (Exception, asyncio.CancelledError) as error:
            cls._observe(CallObservation(context, error=Failure.from_error(error)), observers)
            raise
        cls._observe(CallObservation(context, result=result), observers)
        return result

    @staticmethod
    def _observe(event: E, observers: tuple[Callable[[E], None], ...]) -> None:
        for observe in reversed(observers):
            try:
                # A callback can mutate its own nested JSON without affecting execution or other observers.
                observe(deepcopy(event))
            except (Exception, asyncio.CancelledError) as error:
                logger.warning("Middleware observer failed for %s (%s)", type(event).__name__, type(error).__name__)
