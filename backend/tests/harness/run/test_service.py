"""RunService integration with real memory storage and a test-only execution port."""

import asyncio
from uuid import UUID

import pytest
from pydantic import ValidationError

from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.run.attempt import RunAttemptOutcome
from ai_read_harness.run.context import RunContext
from ai_read_harness.run.exceptions import (
    RunAlreadyExists,
    RunNotFound,
    RunOwnershipLost,
    RunPolicyViolation,
    RunResultUnavailable,
)
from ai_read_harness.run.lifecycle import RunStatus
from ai_read_harness.run.models import RunOptions
from ai_read_harness.run.operations import WorkflowFailed, WorkflowSucceeded
from ai_read_harness.run.policy import RunPolicy, resolve_run_timeout
from ai_read_harness.run.result import (
    RunCancelled,
    RunCompleted,
    RunFailed,
    RunFailure,
    RunTimedOut,
)
from ai_read_harness.run.service import RunService
from ai_read_harness.storage.memory import InMemoryRunRepository, MemoryStore


class Echo:
    identity = WorkflowIdentity(name="echo", version="1")

    async def run(self, input, *, context):
        await context.ensure_active()
        return input


class _TestContext:
    def __init__(self, repository, attempt):
        self._repository = repository
        self._attempt = attempt
        run = attempt.run
        self.run_context = RunContext(
            run_id=run.run_id, attempt=run.last_attempt, deadline=None
        )

    async def ensure_active(self):
        await self._repository.check_ownership(self._attempt.ownership)


class _TestExecutor:
    """Manual checkpoints let tests pause delivery without emulating a Runtime monitor."""

    def __init__(self, repository):
        self._repository = repository
        self.calls = []
        self.started = asyncio.Event()
        self.resume = asyncio.Event()
        self.resume.set()

    @property
    def repository(self):
        return self._repository

    async def execute(self, *, attempt, workflow, input):
        self.calls.append(attempt)
        self.started.set()
        try:
            attempt.run.workflow.require_compatible(workflow.identity)
            output = await workflow.run(
                input, context=_TestContext(self.repository, attempt)
            )
            await self.resume.wait()
        except asyncio.CancelledError:
            await self.repository.release(
                attempt.ownership, outcome=RunAttemptOutcome.TERMINATED
            )
            raise
        except Exception:
            fact = WorkflowFailed(failure=RunFailure.workflow_failed())
        else:
            fact = WorkflowSucceeded()
        record = await self.repository.finalize(attempt.ownership, outcome=fact)
        if record.status is RunStatus.FAILED:
            return RunFailed(run_id=record.run_id, failure=record.failure)
        if record.status is RunStatus.CANCELLED:
            return RunCancelled(run_id=record.run_id)
        if record.status is RunStatus.TIMED_OUT:
            return RunTimedOut(run_id=record.run_id)
        return RunCompleted(run_id=record.run_id, output=output)


@pytest.fixture
def executor():
    return _TestExecutor(InMemoryRunRepository())


@pytest.mark.parametrize(
    "fields",
    [
        {"default_timeout_seconds": 0},
        {"default_timeout_seconds": True},
        {"default_timeout_seconds": None, "allow_unlimited": False},
        {"max_timeout_seconds": 299},
        {"max_timeout_seconds": float("inf")},
        {"max_timeout_seconds": float("nan")},
        {"allow_unlimited": 1},
        {"max_timeout_seconds": -1},
        {"lease_seconds": 0},
        {"lease_seconds": 1e-7},
        {"lease_seconds": float("inf")},
        {"lease_seconds": True},
        {"unknown_option": 5},
    ],
)
def test_policy_validation(fields):
    with pytest.raises(ValidationError):
        RunPolicy(**fields)


def test_finite_cap_and_unlimited_are_independent():
    assert RunPolicy(lease_seconds=5).lease_seconds == 5
    policy = RunPolicy(default_timeout_seconds=60, max_timeout_seconds=60)
    assert resolve_run_timeout(policy, RunOptions()) == 60
    assert resolve_run_timeout(policy, RunOptions(timeout_seconds=60)) == 60
    assert resolve_run_timeout(policy, RunOptions(timeout_seconds=None)) is None
    assert (
        resolve_run_timeout(RunPolicy(default_timeout_seconds=None), RunOptions())
        is None
    )
    with pytest.raises(RunPolicyViolation):
        resolve_run_timeout(policy, RunOptions(timeout_seconds=61))


@pytest.mark.parametrize("timeout", [None, 601])
async def test_reject_before_creation(executor, timeout):
    service = RunService(
        runtime=executor,
        policy=RunPolicy(max_timeout_seconds=600, allow_unlimited=False),
    )
    with pytest.raises(RunPolicyViolation):
        await service.run(
            workflow=Echo(),
            input=1,
            options=RunOptions(run_id="no", timeout_seconds=timeout),
        )
    with pytest.raises(RunNotFound):
        await service.get("no")
    assert not executor.calls


async def test_generic_output_and_defaults(executor):
    service = RunService(runtime=executor)
    payload = object()
    result = await service.run(workflow=Echo(), input=payload)
    assert isinstance(result, RunCompleted) and result.output is payload
    assert UUID(result.run_id).version == 4
    run = await service.get(result.run_id)
    assert run.status is RunStatus.COMPLETED
    assert run.workflow == Echo.identity
    assert run.effective_timeout_seconds == 300
    assert executor.calls[0].ownership.lease_until is None
    assert executor.calls[0].run.last_attempt == 1
    assert await service.cancel(result.run_id) == run


@pytest.mark.parametrize(
    "override,expected",
    [({}, 30), ({"timeout_seconds": None}, None), ({"timeout_seconds": 5}, 5)],
)
async def test_fixed_policy_and_duplicate_id(executor, override, expected):
    service = RunService(runtime=executor, policy=RunPolicy(default_timeout_seconds=30))
    options = RunOptions(run_id="r", **override)
    result = await service.run(workflow=Echo(), input=None, options=options)
    assert result.output is None
    second = RunService(runtime=executor)
    with pytest.raises(RunAlreadyExists):
        await second.run(workflow=Echo(), input=2, options=RunOptions(run_id="r"))
    assert (await second.get("r")).effective_timeout_seconds == expected
    assert len(executor.calls) == 1


async def test_cancel_after_grant(executor):
    service = RunService(runtime=executor)
    executor.resume.clear()
    task = asyncio.create_task(
        service.run(workflow=Echo(), input=1, options=RunOptions(run_id="r"))
    )
    await asyncio.wait_for(executor.started.wait(), timeout=2)
    pending = await service.cancel("r")
    assert (
        pending.status is RunStatus.RUNNING and pending.cancel_requested_at is not None
    )
    assert not task.done()
    executor.resume.set()
    assert await task == RunCancelled(run_id="r")
    assert (await service.get("r")).status is RunStatus.CANCELLED


async def test_external_cancellation_propagates(executor):
    service = RunService(runtime=executor)
    executor.resume.clear()
    task = asyncio.create_task(
        service.run(workflow=Echo(), input=1, options=RunOptions(run_id="r"))
    )
    await asyncio.wait_for(executor.started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await service.get("r")).cancel_requested_at is None
    assert (await executor.repository.list_attempts("r"))[
        0
    ].outcome is RunAttemptOutcome.TERMINATED


async def test_failure_summary(executor):
    class Broken(Echo):
        async def run(self, input, *, context):
            raise RuntimeError("private")

    service = RunService(runtime=executor)
    result = await service.run(workflow=Broken(), input=0)
    assert isinstance(result, RunFailed)
    assert result.failure == (await service.get(result.run_id)).failure
    assert "private" not in result.model_dump_json()


@pytest.mark.parametrize("action", ["cancel", "fail", "claim", "complete"])
async def test_competition_before_first_grant(action):
    store = MemoryStore()
    other = store.management_repository()

    class Interleaved(InMemoryRunRepository):
        async def acquire(self, *, run_id, **kwargs):
            if action == "cancel":
                await other.request_cancel(run_id)
            elif action == "fail":
                await other.finalize_unowned(
                    run_id, failure=RunFailure.workflow_failed()
                )
            else:
                claim = await other.acquire(run_id=run_id)
                if action == "complete":
                    await other.finalize(claim.ownership, outcome=WorkflowSucceeded())
            return await super().acquire(run_id=run_id, **kwargs)

    executor = _TestExecutor(Interleaved(store))
    service = RunService(runtime=executor)
    pending = service.run(workflow=Echo(), input=1, options=RunOptions(run_id="r"))
    if action == "cancel":
        assert await pending == RunCancelled(run_id="r")
    elif action == "fail":
        assert await pending == RunFailed(
            run_id="r", failure=RunFailure.workflow_failed()
        )
    else:
        with pytest.raises(
            RunOwnershipLost if action == "claim" else RunResultUnavailable
        ):
            await pending
    assert not executor.calls


async def test_many_runs_one_service(executor):
    service = RunService(runtime=executor)
    gate = asyncio.Barrier(30)

    class ConcurrentEcho(Echo):
        async def run(self, input, *, context):
            await gate.wait()
            await context.ensure_active()
            return context.run_context.run_id, input

    async with asyncio.timeout(5):
        results = await asyncio.gather(
            *(service.run(workflow=ConcurrentEcho(), input=i) for i in range(30))
        )
    assert all(result.output == (result.run_id, i) for i, result in enumerate(results))
    assert len({result.run_id for result in results}) == 30


async def test_reject_misdirected_result():
    class Misrouted(_TestExecutor):
        async def execute(self, **kwargs):
            result = await super().execute(**kwargs)
            return result.model_copy(update={"run_id": "another-run"})

    service = RunService(runtime=Misrouted(InMemoryRunRepository()))
    with pytest.raises(RunResultUnavailable):
        await service.run(workflow=Echo(), input=1, options=RunOptions(run_id="r"))
    assert (await service.get("r")).status is RunStatus.COMPLETED
