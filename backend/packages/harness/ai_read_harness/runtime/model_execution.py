"""One bounded provider invocation. Streaming output is provisional."""

import asyncio
from collections.abc import Callable
from time import perf_counter

from ai_read_harness.exceptions import RunControlError
from ai_read_harness.models import (
    ModelAdapter,
    ModelRequest,
    ModelResponse,
    reported_token_total,
)
from ai_read_harness.observability.observer import emit
from ai_read_harness.models.exceptions import LLMTimeoutError
from ai_read_harness.run.deadline import effective_deadline
from ai_read_harness.run.exceptions import RunRepositoryUnavailable

from .cancellation import detach, remaining
from .context import _Dispatch


class _ModelTextCallback:
    def __init__(
        self, dispatch: _Dispatch, timer: asyncio.Timeout, sink: Callable[[str], None]
    ):
        self._dispatch: _Dispatch | None = dispatch
        self._timer: asyncio.Timeout | None = timer
        self._sink: Callable[[str], None] | None = sink
        self._caller = asyncio.current_task()
        self.failed: asyncio.Future[BaseException] = (
            asyncio.get_running_loop().create_future()
        )

    def close(self) -> None:
        self._sink = None
        self._caller = None
        self._dispatch = None
        self._timer = None

    def __call__(self, text: str) -> None:
        if (
            self._sink is None
            or self._dispatch is None
            or self._timer is None
            or (self._caller and self._caller.cancelling())
        ):
            return
        try:
            control = self._dispatch.require_current()
            control.check_local_active()
        except (RunControlError, RunRepositoryUnavailable):
            # No blocking authority lookup or replay of suppressed deltas.
            return
        deadline = self._timer.when()
        if deadline is None or control.loop.time() >= deadline:
            return
        try:
            self._sink(text)
        except (Exception, asyncio.CancelledError) as error:
            # Wake the coordinator even if the adapter swallows the exception.
            self.close()
            self.failed.set_result(error)
            raise


async def invoke_model(
    dispatch: _Dispatch,
    model: ModelAdapter,
    request: ModelRequest,
    *,
    timeout_seconds: float,
    on_text: Callable[[str], None] | None,
) -> ModelResponse:
    control = dispatch.require_current()
    if (
        on_text is not None
        and model.capabilities(request.model).supports_streaming is not True
    ):
        on_text = None
    if timeout_seconds is None:
        raise ValueError("Model timeout is required")
    timer = asyncio.timeout(None)
    callback = (
        _ModelTextCallback(dispatch, timer, on_text) if on_text is not None else None
    )

    started = None

    async def call() -> ModelResponse:
        nonlocal started
        try:
            await dispatch.require_current().ensure_active()
            dispatch.require_current().check_local_active()
            deadline = effective_deadline(
                parent_deadline=dispatch.context.run_context.deadline,
                timeout_seconds=timeout_seconds,
                now=control.loop.time(),
            )
            assert deadline is not None
            timer.reschedule(deadline)
            seconds = remaining(deadline)
            if not seconds:
                raise LLMTimeoutError("Model deadline reached before dispatch")
            started = perf_counter()
            emit("model_started")
            # A synchronous log sink can consume time. Never send with a stale budget.
            dispatch.require_current().check_local_active()
            seconds = remaining(deadline)
            if not seconds:
                raise LLMTimeoutError("Model deadline reached before dispatch")
            response = await model.invoke(
                request, timeout_seconds=seconds, on_text=callback
            )
            # An adapter may block the loop or suppress cancellation.
            if control.loop.time() >= deadline:
                raise LLMTimeoutError("Model response arrived too late")
            return response
        finally:
            if callback is not None:
                callback.close()

    async def coordinate() -> ModelResponse:
        # Arm the caller's timeout only after the last authority check in the
        # provider task. A provider suppressing cancellation cannot extend it.
        try:
            async with timer:
                task = asyncio.create_task(call())
                try:
                    signals = {task, control.stopped, dispatch.closed}
                    if callback is not None:
                        signals.add(callback.failed)
                    await asyncio.wait(signals, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    if callback is not None:
                        callback.close()
                    if not task.done():
                        task.cancel()
                    detach(task)
        except TimeoutError as error:
            # Let asyncio distinguish an external cancellation from its own timer.
            dispatch.require_current()._business_allowed()
            raise LLMTimeoutError("Model invocation timed out") from error

        dispatch.require_current()._business_allowed()
        if callback is not None and callback.failed.done():
            raise callback.failed.result()
        try:
            return task.result()
        except RunControlError:
            raise
        except TimeoutError as error:
            raise LLMTimeoutError("Model adapter timed out") from error

    try:
        response = await coordinate()
    except (asyncio.CancelledError, RunControlError, RunRepositoryUnavailable):
        if started is not None:
            emit("model_interrupted", started=started)
        raise
    except Exception:
        if started is not None:
            emit("model_failed", started=started)
        raise
    emit(
        "model_completed",
        started=started,
        reported_tokens=reported_token_total(response.usage),
    )
    return response
