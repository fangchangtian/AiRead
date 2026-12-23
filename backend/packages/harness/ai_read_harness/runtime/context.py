"""Runtime-issued Workflow contexts, scoped to the dispatch and its child tasks."""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from ai_read_harness.exceptions import RunControlError
from ai_read_harness.run.context import RunContext
from ai_read_harness.workflows.context import WorkflowContext

from .control import AttemptControl, _ExecutionPhase


@dataclass(frozen=True, slots=True)
class _WorkflowContext:
    run_context: RunContext
    _control: AttemptControl = field(repr=False)

    async def ensure_active(self) -> None:
        await self._control.ensure_active()


@dataclass(slots=True, repr=False)
class _Dispatch:
    issuer: object
    context: _WorkflowContext
    closed: asyncio.Future[None]

    input_restored: bool = False
    agent_entered: bool = False

    def check_active(self) -> None:
        self.require_current().check_local_active()

    def require_current(self) -> AttemptControl:
        control = self.context._control
        if (
            self.closed.done()
            or _current.get() is not self
            or asyncio.get_running_loop() is not control.loop
            or self.context.run_context is not control.context
            or control.phase is _ExecutionPhase.PREPARING
        ):
            raise RunControlError("Workflow dispatch is no longer current")
        return control


_current: ContextVar[_Dispatch | None] = ContextVar("workflow_dispatch", default=None)


def _resolve_dispatch(issuer: object, context: WorkflowContext) -> _Dispatch:
    dispatch = _current.get()
    if (
        dispatch is None
        or dispatch.issuer is not issuer
        or dispatch.context is not context
    ):
        raise RunControlError("Expected the current Runtime-issued Workflow context")
    dispatch.require_current()
    return dispatch


@contextmanager
def _workflow_scope(
    issuer: object, control: AttemptControl, *, input_restored: bool = False
) -> Iterator[_WorkflowContext]:
    assert control.context is not None
    dispatch = _Dispatch(
        issuer,
        _WorkflowContext(control.context, control),
        control.loop.create_future(),
        input_restored=input_restored,
    )
    token = _current.set(dispatch)
    try:
        yield dispatch.context
    finally:
        # Child tasks inherit the binding. Resetting the parent's variable alone
        # would leave them authorized until the Runtime starts terminal cleanup.
        dispatch.closed.set_result(None)
        _current.reset(token)
