"""Execution handle authority across real dispatches and controlled lifecycle races."""

import asyncio
from dataclasses import replace

import pytest

from ai_read_harness.agent.config import AgentConfig, AgentLimits
from ai_read_harness.assembly import memory_runtime
from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.exceptions import ExecutionTimeoutError, RunControlError
from ai_read_harness.models.settings import ModelSettings
from ai_read_harness.run.exceptions import (
    RunCancellationRequested,
    RunOwnershipLost,
    RunRepositoryUnavailable,
)
from ai_read_harness.run.result import RunCompleted
from ai_read_harness.run.service import RunService
from ai_read_harness.runtime import Runtime, RuntimeConfig
from ai_read_harness.runtime.context import _workflow_scope
from ai_read_harness.runtime.control import (
    AttemptControl,
    _ExecutionPhase,
    _OwnershipState,
)
from ai_read_harness.runtime.execution import AgentExecutionFactory
from ai_read_harness.tools import ToolExecutionConflict, ToolExecutionIntent


CONFIG = AgentConfig(
    name="test",
    instructions="test",
    model_settings=ModelSettings(model="test", max_output_tokens=10),
    limits=AgentLimits(max_steps=2, max_parallel_tools=2),
    model_timeout_seconds=2,
    default_tool_timeout_seconds=1,
)


class Probe:
    identity = WorkflowIdentity(name="probe", version="1")

    async def run(self, input, *, context):
        return await self._execute(input, context=context)

    async def resume(self, input, *, context):
        return await self._execute(input, context=context)

    async def _execute(self, input, *, context):
        return await input(context)


async def test_factory_binds_one_tool_partition_and_checks_configuration():
    runtime = memory_runtime()
    factory = AgentExecutionFactory(runtime=runtime)

    async def probe(context):
        first = await factory.create(context=context, config=CONFIG)
        changed = CONFIG.model_copy(
            update={"limits": AgentLimits(max_steps=2, max_parallel_tools=3)}
        )
        with pytest.raises(ToolExecutionConflict):
            await factory.create(context=context, config=changed)
        other = await factory.create(context=context, config=CONFIG)
        intent = ToolExecutionIntent(
            run_id=context.run_context.run_id,
            call_id="a",
            tool_name="read__x",
            arguments={},
            idempotency_key="a",
        )
        assert first._tool_repository is not None and other._tool_repository is not None
        pending = await first._tool_repository.register(intent)
        assert await other._tool_repository.get("a") == pending
        await other._tool_repository.cancel_waiting(pending)

    result = await RunService(runtime=runtime).run(workflow=Probe(), input=probe)
    assert isinstance(result, RunCompleted)


async def test_real_workflow_factory_origin_shared_handles_and_expiration():
    runtime = memory_runtime()
    factory = AgentExecutionFactory(runtime=runtime)
    other = AgentExecutionFactory(runtime=Runtime(repository=runtime.repository))

    async def probe(context):
        for invalid in (context.run_context, replace(context), object()):
            with pytest.raises(RunControlError):
                await factory.create(context=invalid, config=CONFIG)
        with pytest.raises(RunControlError):
            await other.create(context=context, config=CONFIG)
        first, second = await asyncio.gather(
            *(factory.create(context=context, config=CONFIG) for _ in range(2))
        )
        assert first is not second
        assert first.context is second.context is context.run_context
        assert first._max_parallel_tools == 2
        assert not hasattr(first, "repository")
        assert not hasattr(first, "ownership")
        await asyncio.gather(first.ensure_active(), second.ensure_active())
        first._check_local_active()
        return context, first, second

    result = await RunService(runtime=runtime).run(workflow=Probe(), input=probe)
    assert isinstance(result, RunCompleted)
    context, first, second = result.output
    assert first.context.run_id == result.run_id
    with pytest.raises(RunControlError):
        await factory.create(context=context, config=CONFIG)
    for handle in (first, second):
        with pytest.raises(RunControlError):
            await handle.ensure_active()
        with pytest.raises(RunControlError):
            handle._check_local_active()


async def test_live_concurrent_dispatches_cannot_exchange_handles():
    runtime = memory_runtime()
    service = RunService(runtime=runtime)
    factory = AgentExecutionFactory(runtime=runtime)
    handles = []
    ready = asyncio.Barrier(2)

    async def probe(context):
        handle = await factory.create(context=context, config=CONFIG)
        handles.append((context, handle))
        await ready.wait()
        other_context, other = next(pair for pair in handles if pair[1] is not handle)
        with pytest.raises(RunControlError):
            await other.ensure_active()
        with pytest.raises(RunControlError):
            await factory.create(context=other_context, config=CONFIG)
        await handle.ensure_active()
        await ready.wait()

    async with asyncio.timeout(3):
        results = await asyncio.gather(
            *(service.run(workflow=Probe(), input=probe) for _ in range(2))
        )
    assert all(isinstance(result, RunCompleted) for result in results)


async def setup_control():
    runtime = memory_runtime()
    repo = runtime.repository
    await repo.create(run_id="r", workflow=Probe.identity, effective_timeout_seconds=30)
    claim = await repo.acquire(run_id="r", lease_seconds=10)
    control = AttemptControl(repo, claim, RuntimeConfig())
    await control.ensure_active()
    control.phase = _ExecutionPhase.EXECUTING
    return runtime, control, AgentExecutionFactory(runtime=runtime)


async def test_inherited_child_revoked_before_runtime_stops():
    runtime, control, factory = await setup_control()
    resume = asyncio.Event()

    async def child():
        await resume.wait()
        with pytest.raises(RunControlError):
            handle._check_local_active()
        with pytest.raises(RunControlError):
            await factory.create(context=context, config=CONFIG)

    with _workflow_scope(runtime._issuer, control) as context:
        handle = await factory.create(context=context, config=CONFIG)
        task = asyncio.create_task(child())
    assert control.phase is _ExecutionPhase.EXECUTING
    resume.set()
    await task


@pytest.mark.parametrize(
    "phase",
    [_ExecutionPhase.PREPARING, _ExecutionPhase.STOPPING, _ExecutionPhase.CLOSED],
)
async def test_forbid_nonexecuting_phase(phase):
    runtime, control, factory = await setup_control()
    with _workflow_scope(runtime._issuer, control) as context:
        control.phase = phase
        with pytest.raises(RunControlError):
            await factory.create(context=context, config=CONFIG)


async def test_local_gate_requires_confirmed_authority_and_live_lease():
    runtime, control, factory = await setup_control()
    with _workflow_scope(runtime._issuer, control) as context:
        handle = await factory.create(context=context, config=CONFIG)
        control.state = _OwnershipState.UNCERTAIN
        with pytest.raises(RunRepositoryUnavailable):
            handle._check_local_active()
        await handle.ensure_active()
        handle._check_local_active()
        control.lease_end = control.loop.time()
        with pytest.raises(RunRepositoryUnavailable):
            handle._check_local_active()


@pytest.mark.parametrize(
    "error", [RunCancellationRequested, RunOwnershipLost, ExecutionTimeoutError]
)
async def test_control_signal_preserved(error):
    runtime, control, factory = await setup_control()
    with _workflow_scope(runtime._issuer, control) as context:
        handle = await factory.create(context=context, config=CONFIG)
        control.signal(error())
        with pytest.raises(error):
            handle._check_local_active()
        with pytest.raises(error):
            await handle.ensure_active()
        with pytest.raises(error):
            await factory.create(context=context, config=CONFIG)


async def test_factory_rechecks_repository_even_when_locally_active():
    runtime, control, factory = await setup_control()
    with _workflow_scope(runtime._issuer, control) as context:
        await runtime.repository.request_cancel("r")
        control.check_local_active()
        with pytest.raises(RunCancellationRequested):
            await factory.create(context=context, config=CONFIG)


async def test_successor_fences_old_handles_and_allows_new_dispatch():
    runtime, control, factory = await setup_control()
    repo = runtime.repository
    with _workflow_scope(runtime._issuer, control) as context:
        old = await factory.create(context=context, config=CONFIG)
        await repo.release(control.owner)
        successor = await repo.acquire(run_id="r")
        with pytest.raises(RunOwnershipLost):
            await old.ensure_active()
        with pytest.raises(RunOwnershipLost):
            old._check_local_active()
        with pytest.raises(RunOwnershipLost):
            await factory.create(context=context, config=CONFIG)

    async def probe(context):
        fresh = await factory.create(context=context, config=CONFIG)
        assert fresh.context.attempt == old.context.attempt + 1
        with pytest.raises(RunControlError):
            await old.ensure_active()
        await fresh.ensure_active()

    result = await runtime.execute(attempt=successor, workflow=Probe(), input=probe)
    assert isinstance(result, RunCompleted)
