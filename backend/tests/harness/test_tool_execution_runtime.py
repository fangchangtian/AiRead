"""Attempt-scoped tool integration, using the real store and real executor."""

import asyncio
from dataclasses import replace

import pytest

from ai_read_harness.agent.config import AgentConfig, AgentLimits
from ai_read_harness.agent.execution import ToolExecutionRequest
from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.exceptions import StorageError, ToolExecutionError
from ai_read_harness.models import ModelSettings
from ai_read_harness.run.exceptions import RunOwnershipLost
from ai_read_harness.run.service import RunService
from ai_read_harness.run.result import RunCompleted
from ai_read_harness.runtime import Runtime, RuntimeConfig
from ai_read_harness.runtime.context import _workflow_scope
from ai_read_harness.runtime.control import AttemptControl, _ExecutionPhase
from ai_read_harness.runtime.execution import AgentExecutionFactory
from ai_read_harness.storage.memory import InMemoryRunRepository, MemoryStore
from ai_read_harness.tools import (
    RetryPolicy,
    ToolAttemptStatus,
    ToolBinding,
    ToolCallRejected,
    ToolEffect,
    ToolExecutionConflict,
    ToolExecutionStatus as Status,
    ToolExecutor,
    ToolOutcomeUnknown,
    ToolRegistry,
    ToolResolution,
    ToolTimedOut,
)

IDENTITY = WorkflowIdentity(name="tools", version="1")
CONFIG = AgentConfig(
    name="tools",
    instructions="test",
    model_settings=ModelSettings(model="x", max_output_tokens=20),
    limits=AgentLimits(max_steps=3, max_parallel_tools=2),
    allowed_tools=("test__read",),
    model_timeout_seconds=10,
    default_tool_timeout_seconds=2,
)


def request(index=0):
    return ToolExecutionRequest(
        decision_id="decision",
        step=1,
        index=index,
        name="test__read",
        arguments={"i": index},
    )


def executor(
    handle,
    handler,
    *,
    effect=ToolEffect.READ_ONLY,
    context=None,
    timeout=2,
    schema=None,
    names=CONFIG.allowed_tools,
):
    tools = ToolRegistry()
    tools.register(
        ToolBinding(
            source="test",
            name="read",
            description="test",
            handler=handler,
            effect=effect,
            retry_policy=RetryPolicy.SAFE,
            timeout_seconds=timeout,
            input_schema={"type": "object", "required": ["i"]},
            output_schema=schema,
        )
    )
    return ToolExecutor(
        tools.view(context or handle.context, allowed_names=names),
        default_timeout_seconds=2,
    )


async def setup(verifier=None):
    runs = InMemoryRunRepository(MemoryStore(tool_verifier=verifier))
    runtime = Runtime(repository=runs)
    await runs.create(run_id="r", workflow=IDENTITY, effective_timeout_seconds=30)
    control = AttemptControl(
        runs, await runs.acquire(run_id="r"), RuntimeConfig(control_poll_seconds=0.5)
    )
    await control.ensure_active()
    control.phase = _ExecutionPhase.EXECUTING
    return runtime, control


@pytest.fixture
async def bound():
    runtime, control = await setup()
    with _workflow_scope(runtime._issuer, control) as context:
        yield await AgentExecutionFactory(runtime=runtime).create(
            context=context, config=CONFIG
        )


@pytest.mark.parametrize(
    "reason",
    ["unknown", "write", "context", "allowlist", "view", "arguments", "storage"],
)
async def test_rejection_precedes_registration(bound, reason):
    async def never(call, context):
        pytest.fail("handler entered")

    handle = bound
    req = request()
    options = {}
    if reason == "unknown":
        options["effect"] = ToolEffect.UNKNOWN
    elif reason == "write":
        options["effect"] = ToolEffect.MUTATING
    elif reason == "context":
        options["context"] = bound.context.model_copy()
    elif reason == "allowlist":
        handle = replace(bound, _allowed_tools=frozenset())
    elif reason == "view":
        options["names"] = ()
    elif reason == "arguments":
        req.arguments.clear()
    else:
        handle = replace(bound, _tool_repository=None)
    with pytest.raises(ToolCallRejected):
        await handle.execute_tool(executor(handle, never, **options), req)
    assert await bound._tool_repository.get(req.call_id("r")) is None


@pytest.mark.parametrize("mode", ["success", "failure", "invalid"])
async def test_duplicate_waiters_and_replay(bound, mode):
    count = 0

    async def handler(call, context):
        nonlocal count
        count += 1
        assert context is bound.context
        await asyncio.sleep(0.01)
        if mode == "failure":
            raise ToolExecutionError("sensitive")
        return 4

    tool = executor(
        bound,
        handler,
        effect=ToolEffect.PURE,
        schema=False if mode == "invalid" else None,
    )
    async with asyncio.timeout(3):
        replies = await asyncio.gather(
            *(bound.execute_tool(tool, request()) for _ in range(10))
        )
    assert replies == [replies[0]] * 10
    assert await bound.execute_tool(tool, request()) == replies[0]
    assert count == 1
    assert (
        replies[0].error_code
        == {
            "success": None,
            "failure": "TOOL_EXECUTION_ERROR",
            "invalid": "TOOL_INVALID_OUTPUT",
        }[mode]
    )
    assert len(await bound._tool_repository.list_attempts(request().call_id("r"))) == 1
    with pytest.raises(ToolCallRejected):
        await bound.execute_tool(executor(bound, handler, names=()), request())
    with pytest.raises(ToolExecutionConflict):
        await bound.execute_tool(
            tool, request().model_copy(update={"decision_id": "changed"})
        )


async def test_real_workflow_parallelism():
    runtime = Runtime(
        repository=InMemoryRunRepository(),
        config=RuntimeConfig(control_poll_seconds=30),
    )
    factory = AgentExecutionFactory(runtime=runtime)
    running = peak = 0

    async def read(call, context):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return call.arguments["i"]

    class Workflow:
        identity = IDENTITY

        async def run(self, input, *, context):
            handles = [
                await factory.create(context=context, config=CONFIG) for _ in range(2)
            ]
            tool = executor(handles[0], read)
            return await asyncio.gather(
                *(handles[i % 2].execute_tool(tool, request(i)) for i in range(10))
            )

    async with asyncio.timeout(3):
        result = await RunService(runtime=runtime).run(workflow=Workflow(), input=None)
    assert isinstance(result, RunCompleted)
    assert [r.output for r in result.output] == list(range(10))
    assert peak == 2


async def test_cancel_waiter_keeps_owner_running(bound):
    start, resume = asyncio.Event(), asyncio.Event()

    async def wait(call, context):
        start.set()
        await resume.wait()
        return 42

    tool = executor(bound, wait)
    async with asyncio.timeout(3):
        owner = asyncio.create_task(bound.execute_tool(tool, request()))
        await start.wait()
        waiter = asyncio.create_task(bound.execute_tool(tool, request()))
        await asyncio.sleep(0.03)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        resume.set()
        assert (await owner).output == 42


async def test_queue_excluded_from_tool_timeout(bound):
    async def read(call, context):
        if call.arguments["i"] < 2:
            await asyncio.sleep(0.12)
        return 42

    slow = executor(bound, read)
    async with asyncio.timeout(3):
        first = [
            asyncio.create_task(bound.execute_tool(slow, request(i))) for i in range(2)
        ]
        await asyncio.sleep(0.03)
        result = await bound.execute_tool(
            executor(bound, read, timeout=0.04), request(2)
        )
        assert result.output == 42
        await asyncio.gather(*first)


async def test_stubborn_handler_does_not_extend_timeout(bound):
    resume, stopped = asyncio.Event(), asyncio.Event()

    async def stubborn(call, context):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await resume.wait()
            stopped.set()
            return "late"

    async with asyncio.timeout(3):
        try:
            with pytest.raises(ToolTimedOut):
                await bound.execute_tool(
                    executor(bound, stubborn, timeout=0.05), request()
                )
        finally:
            resume.set()
        await stopped.wait()
    record = await bound._tool_repository.get(request().call_id("r"))
    assert record.record.status is Status.UNKNOWN
    assert record.latest.status is ToolAttemptStatus.TIMED_OUT


async def test_unknown_exhaustion_no_retries(bound):
    seen = []

    async def broken(call, context):
        seen.append(call.arguments["i"])
        raise RuntimeError("lost response")

    tool = executor(bound, broken)
    async with asyncio.timeout(2):
        for index in [0, 1, 0, 2]:
            with pytest.raises(ToolOutcomeUnknown):
                await bound.execute_tool(tool, request(index))
    assert seen == [0, 1]
    assert not await bound._tool_repository.list_attempts(request(2).call_id("r"))


@pytest.mark.parametrize("commit", [True, False])
async def test_settlement_transport_error(bound, monkeypatch, commit):
    repo = bound._tool_repository
    settle = type(repo).settle
    count = 0

    async def handler(call, context):
        nonlocal count
        count += 1
        return "saved"

    async def lost(self, active, outcome):
        if commit:
            await settle(self, active, outcome)
        raise StorageError("no reply")

    monkeypatch.setattr(type(repo), "settle", lost)
    if commit:
        result = await bound.execute_tool(executor(bound, handler), request())
        assert result.output == "saved"
    else:
        with pytest.raises(StorageError):
            await bound.execute_tool(executor(bound, handler), request())
    assert count == 1


@pytest.mark.parametrize("retry", [False, True])
async def test_recovery_from_old_attempt(retry):
    async def verify(snapshot):
        assert snapshot.latest.status is ToolAttemptStatus.UNKNOWN
        return ToolResolution(
            attempt_id=snapshot.latest.attempt_id,
            outcome=Status.RETRYING if retry else Status.SUCCEEDED,
            result=None if retry else "receipt",
        )

    runtime, old = await setup(verify)
    runs = runtime.repository
    factory = AgentExecutionFactory(runtime=runtime)

    async def take_over(call, context):
        await runs.release(old.owner)
        return "discard"

    with _workflow_scope(runtime._issuer, old) as context:
        handle = await factory.create(context=context, config=CONFIG)
        with pytest.raises(RunOwnershipLost):
            await handle.execute_tool(executor(handle, take_over), request())
    successor = AttemptControl(runs, await runs.acquire(run_id="r"), RuntimeConfig())
    await successor.ensure_active()
    successor.phase = _ExecutionPhase.EXECUTING

    async def read(call, context):
        assert retry
        return "retried"

    with _workflow_scope(runtime._issuer, successor) as context:
        handle = await factory.create(context=context, config=CONFIG)
        result = await handle.execute_tool(executor(handle, read), request())
        assert result.output == ("retried" if retry else "receipt")
        history = await handle._tool_repository.list_attempts(request().call_id("r"))
        assert len(history) == (2 if retry else 1)
        assert history[0].status is ToolAttemptStatus.UNKNOWN


async def test_unconfirmed_settlement_wakes_duplicate_without_retry(bound, monkeypatch):
    started = asyncio.Event()
    finish = asyncio.Event()
    calls = 0

    async def read(call, context):
        nonlocal calls
        calls += 1
        started.set()
        await finish.wait()
        return 1

    async def broken(self, active, outcome):
        raise StorageError("unavailable")

    monkeypatch.setattr(type(bound._tool_repository), "settle", broken)
    tool = executor(bound, read)
    async with asyncio.timeout(2):
        first = asyncio.create_task(bound.execute_tool(tool, request()))
        await started.wait()
        second = asyncio.create_task(bound.execute_tool(tool, request()))
        await asyncio.sleep(0.02)
        finish.set()
        errors = await asyncio.gather(first, second, return_exceptions=True)
    assert calls == 1
    assert all(
        isinstance(e, StorageError) and e.code == "TOOL_SETTLEMENT_UNCONFIRMED"
        for e in errors
    )
    assert (
        await bound._tool_repository.get(request().call_id("r"))
    ).record.status is Status.RUNNING


async def test_full_unknown_slots_verified_before_dispatch():
    async def verify(item):
        return ToolResolution(
            attempt_id=item.latest.attempt_id,
            outcome=Status.SUCCEEDED,
            result="verified",
        )

    runtime, control = await setup(verify)
    with _workflow_scope(runtime._issuer, control) as context:
        handle = await AgentExecutionFactory(runtime=runtime).create(
            context=context, config=CONFIG
        )

        async def read(call, context):
            if call.arguments["i"] < 2:
                raise ConnectionError()
            return "third"

        tool = executor(handle, read)
        for i in range(2):
            with pytest.raises(ToolOutcomeUnknown):
                await handle.execute_tool(tool, request(i))
        async with asyncio.timeout(2):
            assert (await handle.execute_tool(tool, request(2))).output == "third"
        assert (await handle.execute_tool(tool, request(0))).output == "verified"


async def test_cancelled_owner_marks_unknown_without_cancelling_run(bound):
    started = asyncio.Event()

    async def wait(call, context):
        started.set()
        await asyncio.Event().wait()

    async with asyncio.timeout(2):
        task = asyncio.create_task(bound.execute_tool(executor(bound, wait), request()))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        repo = bound._tool_repository
        while (await repo.get(request().call_id("r"))).record.status is Status.RUNNING:
            await asyncio.sleep(0)
        assert (await repo.get(request().call_id("r"))).record.status is Status.UNKNOWN
        await bound.ensure_active()


async def test_polling_fallback_without_notifications(bound):
    repo = bound._tool_repository

    class PollOnly:
        register = repo.register
        get = repo.get
        claim = repo.claim
        settle = repo.settle

    bound = replace(bound, _tool_repository=PollOnly())
    calls = 0

    async def read(call, context):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.03)
        return 123

    tool = executor(bound, read)
    async with asyncio.timeout(3):
        results = await asyncio.gather(
            *(bound.execute_tool(tool, request()) for _ in range(2))
        )
    assert calls == 1 and all(r.output == 123 for r in results)


@pytest.mark.parametrize("stage", ["before_dispatch", "settling"])
async def test_cancel_at_claimed_boundaries_never_leaves_running(
    bound, monkeypatch, stage
):
    paused = asyncio.Event()
    repo = bound._tool_repository
    calls = 0

    async def read(call, context):
        nonlocal calls
        calls += 1
        return "ok"

    async def pause(*args, **kwargs):
        paused.set()
        await asyncio.Event().wait()

    if stage == "before_dispatch":
        monkeypatch.setattr(ToolExecutor, "execute", pause)
    else:
        settle = type(repo).settle

        async def delayed(self, active, outcome):
            if outcome.status is ToolAttemptStatus.SUCCEEDED:
                await pause()
            return await settle(self, active, outcome)

        monkeypatch.setattr(type(repo), "settle", delayed)

    async with asyncio.timeout(2):
        task = asyncio.create_task(bound.execute_tool(executor(bound, read), request()))
        await paused.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        while (
            stored := await repo.get(request().call_id("r"))
        ).record.status is Status.RUNNING:
            await asyncio.sleep(0)
    if stage == "before_dispatch":
        assert calls == 0 and stored.record.status is Status.CANCELLED
    else:
        assert calls == 1 and stored.record.status is Status.UNKNOWN


async def test_revocation_during_executor_handoff_prevents_handler(bound, monkeypatch):
    control = bound._dispatch.context._control
    entered = []
    original = ToolExecutor.execute

    async def revoke(self, *args, **kwargs):
        await control.repository.release(control.owner)
        return await original(self, *args, **kwargs)

    async def read(call, context):
        entered.append(call.call_id)

    monkeypatch.setattr(ToolExecutor, "execute", revoke)
    with pytest.raises(RunOwnershipLost):
        await bound.execute_tool(executor(bound, read), request())
    assert not entered


async def test_lost_reply_does_not_accept_conflicting_payload(bound, monkeypatch):
    repo = bound._tool_repository
    original = type(repo).settle

    async def conflict(self, active, outcome):
        await original(self, active, outcome.model_copy(update={"result": {"v": 0}}))
        raise StorageError("reply lost")

    async def read(call, context):
        return {"v": False}

    monkeypatch.setattr(type(repo), "settle", conflict)
    with pytest.raises(StorageError, match=request().call_id("r")):
        await bound.execute_tool(executor(bound, read), request())


async def test_cancel_cleanup_timeout_interrupts_waiters(bound, monkeypatch):
    control = bound._dispatch.context._control
    control.config = RuntimeConfig(cleanup_timeout_seconds=0.05)
    started = asyncio.Event()

    async def stall(*args):
        await asyncio.Event().wait()

    async def read(call, context):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(type(bound._tool_repository), "settle", stall)
    tool = executor(bound, read)
    async with asyncio.timeout(1):
        owner = asyncio.create_task(bound.execute_tool(tool, request()))
        await started.wait()
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
        with pytest.raises(StorageError):
            await bound.execute_tool(tool, request())


async def test_notification_timeout_falls_back_to_polling(bound, monkeypatch):
    async def unavailable(self):
        raise TimeoutError("optional notification unavailable")

    async def read(call, context):
        return 7

    monkeypatch.setattr(type(bound._tool_repository), "tool_version", unavailable)
    assert (await bound.execute_tool(executor(bound, read), request())).output == 7


async def test_cancel_after_commit_keeps_authoritative_result(bound, monkeypatch):
    repo = bound._tool_repository
    settle = type(repo).settle
    committed = asyncio.Event()
    cleanup = asyncio.Event()

    async def delay_reply(self, active, outcome):
        result = await settle(self, active, outcome)
        committed.set()
        await asyncio.Event().wait()
        return result

    async def read(call, context):
        return 42

    original_get = type(repo).get

    async def checked(self, call_id):
        found = await original_get(self, call_id)
        if committed.is_set():
            cleanup.set()
        return found

    monkeypatch.setattr(type(repo), "settle", delay_reply)
    monkeypatch.setattr(type(repo), "get", checked)
    async with asyncio.timeout(2):
        task = asyncio.create_task(bound.execute_tool(executor(bound, read), request()))
        await committed.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        stop = bound._dispatch.context._control.stopped
        check = asyncio.create_task(cleanup.wait())
        try:
            await asyncio.wait({check, stop}, return_when=asyncio.FIRST_COMPLETED)
            await bound.ensure_active()
            assert (await repo.get(request().call_id("r"))).record.result == 42
        finally:
            check.cancel()
            await asyncio.gather(check, return_exceptions=True)


async def test_slow_predispatch_check_does_not_spend_tool_budget(bound, monkeypatch):
    control = bound._dispatch.context._control
    original = control.repository.check_ownership
    checked = False

    async def delayed(owner):
        nonlocal checked
        record = await bound._tool_repository.get(request().call_id("r"))
        if (
            not checked
            and record is not None
            and record.record.status is Status.RUNNING
        ):
            checked = True
            await asyncio.sleep(0.12)
        return await original(owner)

    async def read(call, context):
        assert checked
        return 42

    monkeypatch.setattr(control.repository, "check_ownership", delayed)
    result = await bound.execute_tool(executor(bound, read, timeout=0.06), request())
    assert result.output == 42
