"""End-to-end tests with the real runtime and in-memory authority."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from ai_read_harness.checkpoints import WorkflowIdentity, RecoveryIncompatible
from ai_read_harness.exceptions import RunControlError, ExecutionTimeoutError
from ai_read_harness.run.attempt import RunAttemptOutcome
from ai_read_harness.run.exceptions import (
    RunCancellationRequested,
    RunOwnershipLost,
    RunNotFound,
    RunRepositoryUnavailable,
    RunResultUnavailable,
)
from ai_read_harness.run.lifecycle import RunStatus
from ai_read_harness.run.models import RunOptions
from ai_read_harness.run.operations import WorkflowSucceeded
from ai_read_harness.run.ownership import ClaimedAttempt
from ai_read_harness.run.result import (
    RunCompleted,
    RunFailed,
    RunTimedOut,
    RunCancelled,
)
from ai_read_harness.run.service import RunService
from ai_read_harness.runtime import Runtime, RuntimeConfig
from ai_read_harness.storage.memory import InMemoryRunRepository, MemoryStore


class Echo:
    identity = WorkflowIdentity(name="echo", version="1")

    async def run(self, input, *, context):
        await context.ensure_active()
        return input


class Waiting(Echo):
    def __init__(self):
        self.started = asyncio.Event()
        self.end = asyncio.Event()

    async def run(self, input, *, context):
        self.started.set()
        await self.end.wait()
        return input


class Clock:
    value = datetime(2026, 1, 1, tzinfo=UTC)

    def now(self):
        return self.value


async def claim(repo, *, lease=None, timeout=10):
    await repo.create(
        run_id="r", workflow=Echo.identity, effective_timeout_seconds=timeout
    )
    return await repo.acquire(run_id="r", lease_seconds=lease)


async def test_default_assembly_isolated():
    s = RunService.in_memory()
    payload = object()
    result = await s.run(workflow=Echo(), input=payload)
    assert isinstance(result, RunCompleted) and result.output is payload
    assert (await s.get(result.run_id)).status is RunStatus.COMPLETED
    with pytest.raises(RunNotFound):
        await RunService.in_memory().get(result.run_id)


@pytest.mark.parametrize("name", list(RuntimeConfig.model_fields))
@pytest.mark.parametrize("value", [0, -1, True, float("inf")])
def test_config(name, value):
    with pytest.raises(ValidationError):
        RuntimeConfig(**{name: value})


@pytest.mark.parametrize("lease", [None, 2])
async def test_duration_required_only_for_leased_attempts(lease):
    granted = await claim(InMemoryRunRepository(), lease=lease)
    assert granted.lease_seconds == lease
    with pytest.raises(ValidationError):
        ClaimedAttempt(
            run=granted.run,
            ownership=granted.ownership,
            lease_seconds=None if lease else 2,
        )


async def test_concurrent_cancellation_isolated_and_immediate():
    repo = InMemoryRunRepository()
    service = RunService(
        runtime=Runtime(repository=repo, config=RuntimeConfig(control_poll_seconds=60))
    )
    a, b = Waiting(), Waiting()
    async with asyncio.timeout(2):
        tasks = [
            asyncio.create_task(
                service.run(workflow=w, input=k, options=RunOptions(run_id=k))
            )
            for k, w in [("a", a), ("b", b)]
        ]
        await asyncio.gather(a.started.wait(), b.started.wait())
        await service.cancel("b")
        assert isinstance(await tasks[1], RunCancelled)
        assert not tasks[0].done()
        a.end.set()
        assert (await tasks[0]).output == "a"


async def test_cancel_before_start_skips_workflow():
    repo = InMemoryRunRepository()
    grant = await claim(repo)
    await repo.request_cancel("r")
    w = Waiting()
    result = await Runtime(repository=repo).execute(
        attempt=grant, workflow=w, input=None
    )
    assert isinstance(result, RunCancelled) and not w.started.is_set()


@pytest.mark.parametrize("where", ["entry", "return", "exit"])
async def test_deadline_at_boundaries(where):
    clock = Clock()
    repo = InMemoryRunRepository(MemoryStore(clock=clock))
    grant = await claim(repo)
    entered = []

    def advance(stage):
        if where == stage:
            clock.value += timedelta(seconds=10)

    class Late(Echo):
        async def run(self, input, *, context):
            entered.append(True)
            try:
                advance("return")
                return "late"
            finally:
                advance("exit")

    advance("entry")
    result = await Runtime(repository=repo).execute(
        attempt=grant, workflow=Late(), input=None
    )
    assert isinstance(result, RunTimedOut)
    assert bool(entered) == (where != "entry")


async def test_hung_workflow_timed_out_and_cleanup_error_does_not_override():
    class BrokenCleanup(Echo):
        async def run(self, input, *, context):
            try:
                await asyncio.Future()
            finally:
                raise ValueError("cleanup")

    async with asyncio.timeout(2):
        result = await RunService.in_memory().run(
            workflow=BrokenCleanup(),
            input=None,
            options=RunOptions(timeout_seconds=0.05),
        )
    assert isinstance(result, RunTimedOut)


@pytest.mark.parametrize("exception", [ValueError, TimeoutError])
async def test_business_error_is_safe_failure(exception):
    class Broken(Echo):
        async def run(self, input, *, context):
            raise exception("private")

    result = await RunService.in_memory().run(workflow=Broken(), input=None)
    assert isinstance(result, RunFailed) and "private" not in result.model_dump_json()


@pytest.mark.parametrize(
    "error",
    [
        RunOwnershipLost,
        ExecutionTimeoutError,
        RunCancellationRequested,
        asyncio.CancelledError,
    ],
)
async def test_workflow_cannot_forge_control_facts(error):
    original = error()

    class Broken(Echo):
        async def run(self, input, *, context):
            raise original

    repo = InMemoryRunRepository()
    grant = await claim(repo)
    with pytest.raises(error) as exc:
        await Runtime(repository=repo).execute(
            attempt=grant, workflow=Broken(), input=None
        )
    assert exc.value is original
    assert (await repo.get("r")).status is RunStatus.RUNNING
    assert (await repo.acquire(run_id="r")).ownership.attempt == 2


async def test_host_cancel_survives_failed_cleanup():
    class Broken(Waiting):
        async def run(self, input, *, context):
            try:
                return await super().run(input, context=context)
            finally:
                raise ValueError("cleanup")

    w = Broken()
    repo = InMemoryRunRepository()
    grant = await claim(repo)
    task = asyncio.create_task(
        Runtime(repository=repo).execute(attempt=grant, workflow=w, input=None)
    )
    await asyncio.wait_for(w.started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await repo.list_attempts("r"))[0].outcome is RunAttemptOutcome.TERMINATED
    assert (await repo.get("r")).cancel_requested_at is None


async def test_identity_mismatch_is_recoverable():
    repo = InMemoryRunRepository()
    grant = await claim(repo)
    w = Waiting()
    w.identity = WorkflowIdentity(name="echo", version="2")
    with pytest.raises(RecoveryIncompatible):
        await Runtime(repository=repo).execute(attempt=grant, workflow=w, input=None)
    assert not w.started.is_set()
    assert (await repo.list_attempts("r"))[0].error_code == "WORKFLOW_IDENTITY_MISMATCH"
    assert (await repo.acquire(run_id="r")).ownership.attempt == 2


async def test_noncooperative_task_is_fenced():
    late = asyncio.Event()

    class Stubborn(Waiting):
        async def run(self, input, *, context):
            try:
                return await super().run(input, context=context)
            except asyncio.CancelledError:
                await self.end.wait()
                with pytest.raises(RunControlError):
                    await context.ensure_active()
                late.set()
                raise RuntimeError("late")

    w = Stubborn()
    repo = InMemoryRunRepository()
    service = RunService(
        runtime=Runtime(
            repository=repo, config=RuntimeConfig(cleanup_timeout_seconds=0.05)
        )
    )
    task = asyncio.create_task(
        service.run(workflow=w, input=None, options=RunOptions(run_id="r"))
    )
    try:
        await asyncio.wait_for(w.started.wait(), 2)
        await service.cancel("r")
        assert isinstance(await asyncio.wait_for(task, 1), RunCancelled)
    finally:
        w.end.set()
    await asyncio.wait_for(late.wait(), 1)
    assert (await repo.get("r")).status is RunStatus.CANCELLED


async def test_takeover_cancels_previous_attempt():
    repo = InMemoryRunRepository()
    grant = await claim(repo)
    w = Waiting()
    task = asyncio.create_task(
        Runtime(repository=repo).execute(attempt=grant, workflow=w, input=None)
    )
    await asyncio.wait_for(w.started.wait(), 2)
    await repo.release(grant.ownership)
    new = await repo.acquire(run_id="r")
    with pytest.raises(RunOwnershipLost):
        await asyncio.wait_for(task, 2)
    assert (await repo.check_ownership(new.ownership)).ownership == new.ownership


async def test_renewal_keeps_original_duration():
    class Observed(InMemoryRunRepository):
        renewed = asyncio.Event()

        async def renew(self, ownership, *, lease_seconds):
            self.duration = lease_seconds
            result = await super().renew(ownership, lease_seconds=lease_seconds)
            self.renewed.set()
            return result

    repo = Observed()
    grant = await claim(repo, lease=0.6)
    w = Waiting()
    task = asyncio.create_task(
        Runtime(repository=repo).execute(attempt=grant, workflow=w, input=1)
    )
    await asyncio.wait_for(repo.renewed.wait(), 2)
    w.end.set()
    assert (await task).output == 1
    assert repo.duration == 0.6


@pytest.mark.parametrize("recover", [True, False])
async def test_uncertainty(recover):
    class Offline(InMemoryRunRepository):
        calls = 0

        async def check_ownership(self, owner):
            self.calls += 1
            if self.calls == 1 or not recover:
                raise RunRepositoryUnavailable()
            return await super().check_ownership(owner)

    repo = Offline()
    grant = await claim(repo)
    runtime = Runtime(
        repository=repo,
        config=RuntimeConfig(ownership_uncertainty_timeout_seconds=0.15),
    )
    op = runtime.execute(attempt=grant, workflow=Echo(), input=1)
    if recover:
        assert (await op).output == 1
    else:
        with pytest.raises(RunRepositoryUnavailable):
            await asyncio.wait_for(op, 1)
        assert (await repo.get("r")).status is RunStatus.RUNNING


@pytest.mark.parametrize("committed", [True, False])
async def test_lost_response_without_replaying_workflow(committed):
    calls = []

    class Observed(Echo):
        async def run(self, input, *, context):
            calls.append(1)
            return "once"

    class Unreliable(InMemoryRunRepository):
        first = True

        async def finalize(self, owner, *, outcome):
            if self.first:
                self.first = False
                if committed:
                    await super().finalize(owner, outcome=outcome)
                raise RunRepositoryUnavailable()
            return await super().finalize(owner, outcome=outcome)

    repo = Unreliable()
    result = await RunService(runtime=Runtime(repository=repo)).run(
        workflow=Observed(), input=None
    )
    assert calls == [1] and result.output == "once"


async def test_new_generation_output_never_replaced():
    class Interleaved(InMemoryRunRepository):
        async def finalize(self, owner, *, outcome):
            await self.release(owner)
            successor = await self.acquire(run_id=owner.run_id)
            await super().finalize(successor.ownership, outcome=WorkflowSucceeded())
            raise RunRepositoryUnavailable()

    repo = Interleaved()
    with pytest.raises(RunResultUnavailable):
        await RunService(runtime=Runtime(repository=repo)).run(
            workflow=Echo(), input="stale"
        )


async def test_slow_terminal_write_keeps_lease():
    class SlowCommit(InMemoryRunRepository):
        renewals = 0

        async def renew(self, owner, *, lease_seconds):
            grant = await super().renew(owner, lease_seconds=lease_seconds)
            self.renewals += 1
            return grant

        async def finalize(self, owner, *, outcome):
            await asyncio.sleep(0.5)
            return await super().finalize(owner, outcome=outcome)

    repo = SlowCommit()
    grant = await claim(repo, lease=0.3)
    result = await Runtime(repository=repo).execute(
        attempt=grant, workflow=Echo(), input=1
    )
    assert result.output == 1
    assert repo.renewals >= 2


async def test_notification_outage_falls_back_to_polling():
    class NoNotifications(InMemoryRunRepository):
        calls = 0

        async def wait_for_change(self, run_id, *, after):
            self.calls += 1
            raise RunRepositoryUnavailable()

    repo = NoNotifications()
    svc = RunService(
        runtime=Runtime(
            repository=repo, config=RuntimeConfig(control_poll_seconds=0.02)
        )
    )
    w = Waiting()
    async with asyncio.timeout(2):
        task = asyncio.create_task(
            svc.run(workflow=w, input=None, options=RunOptions(run_id="r"))
        )
        await w.started.wait()
        await svc.cancel("r")
        assert isinstance(await task, RunCancelled)
        assert repo.calls == 1


async def test_change_between_check_and_subscription_is_visible():
    repo = InMemoryRunRepository()
    await claim(repo)
    version = await repo.wait_for_change("r", after=0)
    await repo.request_cancel("r")
    async with asyncio.timeout(1):
        assert await repo.wait_for_change("r", after=version) > version


async def test_no_notifier_repository():
    class PollOnly:
        def __init__(self, repository):
            self.check_ownership = repository.check_ownership
            self.finalize = repository.finalize

    repo = InMemoryRunRepository()
    grant = await claim(repo)
    w = Waiting()
    runtime = Runtime(
        repository=PollOnly(repo), config=RuntimeConfig(control_poll_seconds=0.01)
    )
    async with asyncio.timeout(2):
        task = asyncio.create_task(
            runtime.execute(attempt=grant, workflow=w, input=None)
        )
        await w.started.wait()
        await repo.request_cancel("r")
        assert isinstance(await task, RunCancelled)


async def test_unresponsive_confirmation_cannot_hold_coordinator():
    class Hanging(InMemoryRunRepository):
        async def finalize(self, owner, *, outcome):
            await asyncio.Future()

    repo = Hanging()
    runtime = Runtime(
        repository=repo, config=RuntimeConfig(cleanup_timeout_seconds=0.05)
    )
    grant = await claim(repo)
    with pytest.raises(RunRepositoryUnavailable):
        await asyncio.wait_for(
            runtime.execute(attempt=grant, workflow=Echo(), input=None), 1
        )


async def test_control_loss_cannot_be_swallowed():
    repo = InMemoryRunRepository()
    grant = await claim(repo)

    class Swallow(Echo):
        async def run(self, input, *, context):
            await repo.release(grant.ownership)
            try:
                await context.ensure_active()
            except RunOwnershipLost:
                await asyncio.Future()

    with pytest.raises(RunOwnershipLost):
        await asyncio.wait_for(
            Runtime(repository=repo).execute(
                attempt=grant, workflow=Swallow(), input=None
            ),
            1,
        )


async def test_commit_without_response_reads_back_within_budget():
    class NoResponse(InMemoryRunRepository):
        async def finalize(self, owner, *, outcome):
            await super().finalize(owner, outcome=outcome)
            await asyncio.Future()

    repo = NoResponse()
    runtime = Runtime(
        repository=repo, config=RuntimeConfig(cleanup_timeout_seconds=0.2)
    )
    grant = await claim(repo)
    result = await runtime.execute(attempt=grant, workflow=Echo(), input="confirmed")
    assert result.output == "confirmed"


@pytest.mark.parametrize("release_offline", [False, True])
async def test_unleased_admission_fault_does_not_strand_run(release_offline):
    class Offline(InMemoryRunRepository):
        async def load_workflow_input(self, ownership):
            raise RunRepositoryUnavailable("input offline")

        async def release(self, *args, **kwargs):
            if release_offline:
                raise RunRepositoryUnavailable("release offline")
            return await super().release(*args, **kwargs)

    store = MemoryStore()
    repo = Offline(store)
    other = InMemoryRunRepository(store)
    grant = await claim(repo)
    with pytest.raises(RunRepositoryUnavailable, match="input offline"):
        await Runtime(repository=repo).execute(
            attempt=grant, workflow=Echo(), input=None
        )
    with pytest.raises(RunOwnershipLost):
        await other.check_ownership(grant.ownership)
    successor = await other.acquire(run_id="r")
    assert isinstance(successor, ClaimedAttempt) and successor.ownership.attempt == 2
    assert successor.run.deadline_at == grant.run.deadline_at
    if not release_offline:
        assert (await repo.list_attempts("r"))[
            0
        ].outcome is RunAttemptOutcome.EXECUTION_FAILED
    with pytest.raises(RunOwnershipLost):
        await other.finalize(grant.ownership, outcome=WorkflowSucceeded())
    await other.release(successor.ownership)
    assert (await other.request_cancel("r")).status is RunStatus.CANCELLED


async def test_unleased_late_terminal_commit_is_fenced():
    proceed = asyncio.Event()
    late = asyncio.Event()

    class Slow(InMemoryRunRepository):
        async def finalize(self, owner, *, outcome):
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                await proceed.wait()
            try:
                return await super().finalize(owner, outcome=outcome)
            except RunOwnershipLost:
                late.set()
                raise

    repo = Slow()
    grant = await claim(repo)
    runtime = Runtime(
        repository=repo, config=RuntimeConfig(cleanup_timeout_seconds=0.1)
    )
    with pytest.raises(RunRepositoryUnavailable):
        await runtime.execute(attempt=grant, workflow=Echo(), input=1)
    proceed.set()
    await asyncio.wait_for(late.wait(), 2)
    assert (await repo.request_cancel("r")).status is RunStatus.CANCELLED


async def test_retirement_never_revokes_successor_or_leased_owner():
    repo = InMemoryRunRepository()
    grant = await claim(repo)
    await repo.release(grant.ownership)
    new = await repo.acquire(run_id="r")
    await repo.retire_unleased(grant.ownership)
    assert (await repo.check_ownership(new.ownership)).ownership == new.ownership
    await repo.release(new.ownership)
    leased = await repo.acquire(run_id="r", lease_seconds=10)
    await repo.retire_unleased(leased.ownership)
    assert (await repo.check_ownership(leased.ownership)).ownership == leased.ownership
