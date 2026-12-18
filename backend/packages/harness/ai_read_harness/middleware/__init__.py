from collections.abc import Awaitable, Callable

from ai_read_harness.contracts import JSONObject
from ai_read_harness.models import ModelRequest, ModelToolCall
from ai_read_harness.run.context import RunContext
from ai_read_harness.middleware.engine import (
    CallObservation as CallObservation,
    Failure as Failure,
    MiddlewareEngine as MiddlewareEngine,
    MiddlewareRejected as MiddlewareRejected,
    RunObservation as RunObservation,
    StepContext as StepContext,
    ToolInvocation as ToolInvocation,
)


# Raising stops dispatch. Tool hooks may change arguments only, before validation and persistence.
BeforeModel = Callable[[RunContext, ModelRequest], Awaitable[ModelRequest]]
BeforeTool = Callable[[RunContext, ModelToolCall], Awaitable[JSONObject]]
