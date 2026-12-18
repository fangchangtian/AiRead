"""Single-call boundaries with real Attempt authority and a controlled adapter."""

import asyncio
import time

import pytest

from ai_read_harness.agent.config import AgentConfig, AgentLimits
from ai_read_harness.assembly import memory_runtime
from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.exceptions import ExecutionTimeoutError, RunControlError
from ai_read_harness.models import (
    FinishReason,
    ModelCapabilities,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelSettings,
)
from ai_read_harness.models.exceptions import LLMRateLimitError, LLMTimeoutError
from ai_read_harness.run.exceptions import RunCancellationRequested, RunOwnershipLost
from ai_read_harness.run.models import RunOptions
from ai_read_harness.run.result import RunCancelled, RunCompleted, RunTimedOut
from ai_read_harness.run.service import RunService
from ai_read_harness.runtime import RuntimeConfig
from ai_read_harness.runtime.context import _workflow_scope
from ai_read_harness.runtime.control import (
    AttemptControl,
    _ExecutionPhase,
    _OwnershipState,
)
from ai_read_harness.runtime.execution import AgentExecutionFactory

IDENTITY = WorkflowIdentity(name="model", version="1")
CONFIG = AgentConfig(
    name="test",
    instructions="test",
    model_settings=ModelSettings(model="test", max_output_tokens=10),
    limits=AgentLimits(max_steps=2),
    model_timeout_seconds=2,
    default_tool_timeout_seconds=1,
)
REQUEST = ModelRequest(
    model="test",
    max_output_tokens=10,
    messages=(ModelMessage(role="user", content="hello"),),
)
RESPONSE = ModelResponse(
    finish_reason=FinishReason.LENGTH,
    message=ModelMessage(role="assistant", content="hello"),
)


class Adapter:
    def __init__(self, action=None, streaming=True):
        self.action = action
        self.streaming = streaming
        self.calls = []

    def capabilities(self, model):
        assert model == REQUEST.model
        return ModelCapabilities(supports_streaming=self.streaming)

    async def invoke(self, request, *, timeout_seconds, on_text):
        assert request is REQUEST
        self.calls.append((timeout_seconds, on_text))
        if self.action:
            await self.action(on_text)
        elif on_text:
            on_text("hello")
        return RESPONSE


@pytest.fixture
async def bound():
    runtime = memory_runtime()
    repo = runtime.repository
    await repo.create(run_id="r", workflow=IDENTITY, effective_timeout_seconds=30)
    claim = await repo.acquire(run_id="r")
    control = AttemptControl(repo, claim, RuntimeConfig())
    await control.ensure_active()
    control.phase = _ExecutionPhase.EXECUTING
    with _workflow_scope(runtime._issuer, control) as context:
        handle = await AgentExecutionFactory(runtime=runtime).create(
            context=context, config=CONFIG
        )
        yield handle, control


@pytest.mark.parametrize("streaming", [False, None, True])
@pytest.mark.parametrize("requested", [False, True])
async def test_capability_matrix_and_run_cap(bound, streaming, requested):
    handle, _ = bound
    model = Adapter(streaming=streaming)
    texts = []
    result = await handle.invoke_model(
        model, REQUEST, timeout_seconds=100, on_text=texts.append if requested else None
    )
    assert result is RESPONSE
    [(seconds, callback)] = model.calls
    assert 0 < seconds <= 30
    if requested and streaming:
        callback("too late")
        assert texts == ["hello"]
    else:
        assert callback is None and texts == []


@pytest.mark.parametrize("timeout", [None, 0, -1, True, float("nan"), float("inf")])
async def test_bad_timeout_never_dispatched(bound, timeout):
    handle, _ = bound
    model = Adapter()
    with pytest.raises(ValueError):
        await handle.invoke_model(model, REQUEST, timeout_seconds=timeout)
    assert not model.calls


async def test_stream_failure_no_retry_and_preserve_exception(bound):
    handle, _ = bound
    texts = []
    error = LLMRateLimitError(retry_after_seconds=7)

    async def fail(callback):
        callback("first")
        raise error

    model = Adapter(fail)
    with pytest.raises(LLMRateLimitError) as caught:
        await handle.invoke_model(
            model, REQUEST, timeout_seconds=1, on_text=texts.append
        )
    assert caught.value is error
    [(seconds, callback)] = model.calls
    assert 0 < seconds <= 1
    callback("late")
    assert texts == ["first"]


@pytest.mark.parametrize("hang", [True, False])
async def test_callback_failure_survives_suppression(bound, hang):
    handle, _ = bound
    error = TimeoutError("sink failed")

    def fail(text):
        raise error

    async def swallow(callback):
        try:
            callback("first")
        except TimeoutError:
            callback("again")
            if hang:
                await asyncio.Event().wait()

    async with asyncio.timeout(2):
        with pytest.raises(TimeoutError) as caught:
            await handle.invoke_model(
                Adapter(swallow), REQUEST, timeout_seconds=10, on_text=fail
            )
    assert caught.value is error


async def test_uncertainty_suppresses_only_provisional_deltas(bound):
    handle, control = bound
    texts = []

    async def stream(callback):
        callback("first")
        control.state = _OwnershipState.UNCERTAIN
        callback("suppressed")
        await control.ensure_active()
        callback("last")
        control.state = _OwnershipState.UNCERTAIN

    assert (
        await handle.invoke_model(
            Adapter(stream), REQUEST, timeout_seconds=1, on_text=texts.append
        )
        is RESPONSE
    )
    assert texts == ["first", "last"]
    assert control.state is _OwnershipState.ACTIVE


@pytest.mark.parametrize("cancel", [True, False])
async def test_repository_change_before_response_rejects_delivery(bound, cancel):
    handle, control = bound

    async def change(callback):
        if cancel:
            await control.repository.request_cancel("r")
        else:
            await control.repository.release(control.owner)
            await control.repository.acquire(run_id="r")

    with pytest.raises(RunCancellationRequested if cancel else RunOwnershipLost):
        await handle.invoke_model(Adapter(change), REQUEST, timeout_seconds=1)


@pytest.mark.parametrize(
    "error", [RunOwnershipLost, RunCancellationRequested, ExecutionTimeoutError]
)
async def test_control_interrupts_inflight_and_closes_callback(bound, error):
    handle, control = bound
    cancelled = asyncio.Event()
    texts = []

    async def wait(callback):
        control.signal(error())
        callback("forbidden")
        try:
            await asyncio.Event().wait()
        finally:
            callback("late")
            cancelled.set()

    async with asyncio.timeout(2):
        with pytest.raises(error):
            await handle.invoke_model(
                Adapter(wait), REQUEST, timeout_seconds=10, on_text=texts.append
            )
        await cancelled.wait()
    assert not texts


async def test_provider_timeout_and_run_timeout_are_distinct(bound):
    handle, _ = bound
    for error in (TimeoutError(), ExecutionTimeoutError()):

        async def fail(callback):
            raise error

        expected = (
            ExecutionTimeoutError
            if isinstance(error, RunControlError)
            else LLMTimeoutError
        )
        with pytest.raises(expected) as caught:
            await handle.invoke_model(Adapter(fail), REQUEST, timeout_seconds=1)
        assert caught.value is error or caught.value.__cause__ is error


async def test_adapter_ignoring_cancel_cannot_publish_during_next_call(bound):
    handle, _ = bound
    resume, finished = asyncio.Event(), asyncio.Event()
    texts = []

    async def stubborn(callback):
        callback("first")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await resume.wait()
            callback("late")
            finished.set()

    async def next_call(callback):
        resume.set()
        await finished.wait()
        callback("second")

    async with asyncio.timeout(3):
        try:
            with pytest.raises(LLMTimeoutError):
                await handle.invoke_model(
                    Adapter(stubborn),
                    REQUEST,
                    timeout_seconds=0.1,
                    on_text=texts.append,
                )
            await handle.invoke_model(
                Adapter(next_call), REQUEST, timeout_seconds=1, on_text=texts.append
            )
        finally:
            resume.set()
    assert texts == ["first", "second"]


async def test_blocking_adapter_late_return_and_text_rejected(bound):
    handle, _ = bound
    texts = []

    async def late(callback):
        time.sleep(0.04)
        callback("late")

    with pytest.raises(LLMTimeoutError):
        await handle.invoke_model(
            Adapter(late), REQUEST, timeout_seconds=0.02, on_text=texts.append
        )
    assert not texts


@pytest.mark.parametrize("cancel", [True, False])
async def test_real_workflow_invocation(cancel):
    runtime = memory_runtime()
    service = RunService(runtime=runtime)
    factory = AgentExecutionFactory(runtime=runtime)
    texts = []

    class Workflow:
        identity = IDENTITY

        async def run(self, input, *, context):
            handle = await factory.create(context=context, config=CONFIG)

            async def stream(callback):
                callback("hello")
                if cancel:
                    await service.cancel(handle.context.run_id)
                    await asyncio.Event().wait()

            return await handle.invoke_model(
                Adapter(stream), REQUEST, timeout_seconds=5, on_text=texts.append
            )

    async with asyncio.timeout(3):
        result = await service.run(workflow=Workflow(), input=None)
    assert texts == ["hello"]
    assert isinstance(result, RunCancelled if cancel else RunCompleted)
    if not cancel:
        assert result.output is RESPONSE


async def test_workflow_return_interrupts_inherited_model_call():
    runtime = memory_runtime()
    factory = AgentExecutionFactory(runtime=runtime)
    started, stopped = asyncio.Event(), asyncio.Event()
    texts = []

    async def stream(callback):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            callback("late")
            stopped.set()

    class Workflow:
        identity = IDENTITY

        async def run(self, input, *, context):
            handle = await factory.create(context=context, config=CONFIG)
            task = asyncio.create_task(
                handle.invoke_model(
                    Adapter(stream), REQUEST, timeout_seconds=10, on_text=texts.append
                )
            )
            await started.wait()
            return task

    async with asyncio.timeout(3):
        result = await RunService(runtime=runtime).run(workflow=Workflow(), input=None)
        assert isinstance(result, RunCompleted)
        with pytest.raises(RunControlError):
            await result.output
        await stopped.wait()
    assert not texts


async def test_run_deadline_wins_over_model_timer():
    runtime = memory_runtime()
    factory = AgentExecutionFactory(runtime=runtime)
    stopped = asyncio.Event()

    async def wait(callback):
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    model = Adapter(wait)

    class Workflow:
        identity = IDENTITY

        async def run(self, input, *, context):
            handle = await factory.create(context=context, config=CONFIG)
            return await handle.invoke_model(model, REQUEST, timeout_seconds=5)

    async with asyncio.timeout(3):
        result = await RunService(runtime=runtime).run(
            workflow=Workflow(), input=None, options=RunOptions(timeout_seconds=0.25)
        )
        assert isinstance(result, RunTimedOut)
        [(seconds, _)] = model.calls
        assert 0 < seconds <= 0.25
        await stopped.wait()


async def test_cancelled_caller_closes_callback_before_adapter_cleanup(bound):
    handle, _ = bound
    started, stopped = asyncio.Event(), asyncio.Event()
    texts = []

    async def stream(callback):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            callback("late")
            stopped.set()

    async with asyncio.timeout(3):
        task = asyncio.create_task(
            handle.invoke_model(
                Adapter(stream), REQUEST, timeout_seconds=10, on_text=texts.append
            )
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await stopped.wait()
    assert not texts


async def test_revoked_during_model_handoff_never_dispatches(bound):
    handle, control = bound

    class Revoke(Adapter):
        def capabilities(self, model):
            self.release = asyncio.create_task(
                control.repository.release(control.owner)
            )
            return super().capabilities(model)

    model = Revoke()
    texts = []
    with pytest.raises(RunOwnershipLost):
        await handle.invoke_model(
            model, REQUEST, timeout_seconds=1, on_text=texts.append
        )
    await model.release
    assert not model.calls and not texts


async def test_slow_handoff_check_does_not_spend_model_call_budget(bound, monkeypatch):
    handle, control = bound
    original = control.repository.check_ownership
    checks = 0

    async def delayed(owner):
        nonlocal checks
        checks += 1
        if checks == 2:
            await asyncio.sleep(0.12)
        return await original(owner)

    monkeypatch.setattr(control.repository, "check_ownership", delayed)
    model = Adapter()
    assert await handle.invoke_model(model, REQUEST, timeout_seconds=0.06) is RESPONSE
    assert checks >= 3
    assert 0 < model.calls[0][0] <= 0.06
