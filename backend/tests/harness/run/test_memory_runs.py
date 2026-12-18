import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError

from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.run.attempt import RunAttemptOutcome as Outcome
from ai_read_harness.run.exceptions import (
    InvalidRunTransition,
    RunAlreadyExists,
    RunNotFound,
    RunOwnershipLost,
    RunRepositoryUnavailable,
)
from ai_read_harness.run.lifecycle import RunStatus as Status
from ai_read_harness.run.models import RunRecord
from ai_read_harness.run.operations import (
    AcquireRejectReason as Reason,
    WorkflowFailed,
    WorkflowSucceeded,
)
from ai_read_harness.run.ownership import ClaimedAttempt
from ai_read_harness.run.repository import RunRepository
from ai_read_harness.run.result import RunFailure
from ai_read_harness.storage.memory import InMemoryRunRepository, MemoryStore

WORKFLOW = WorkflowIdentity(name="echo", version="1")
START = datetime(2026, 1, 1, tzinfo=UTC)
SUCCESS = WorkflowSucceeded()
FAILURE = RunFailure.workflow_failed()


class FakeClock:
    def __init__(self):
        self.time = START

    def now(self):
        return self.time

    def advance(self, seconds):
        self.time += timedelta(seconds=seconds)


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def store(clock):
    return MemoryStore(clock=clock)


@pytest.fixture
def repo(store) -> RunRepository:
    return InMemoryRunRepository(store)


async def create(repo, run_id="r", timeout=10):
    return await repo.create(
        run_id=run_id, workflow=WORKFLOW, effective_timeout_seconds=timeout
    )


async def start(repo, lease=None, timeout=10):
    await create(repo, timeout=timeout)
    return (await repo.acquire(run_id="r", lease_seconds=lease)).ownership


async def race(*operations):
    gate = asyncio.Barrier(len(operations))

    async def worker(op):
        await gate.wait()
        return await op

    return await asyncio.gather(
        *(worker(op) for op in operations), return_exceptions=True
    )


async def test_competing_create_and_acquire(store, repo):
    handles = [InMemoryRunRepository(store) for _ in range(100)]
    results = await race(*(create(h) for h in handles))
    assert sum(isinstance(x, RunRecord) for x in results) == 1
    assert sum(isinstance(x, RunAlreadyExists) for x in results) == 99
    claims = await race(*(h.acquire(run_id="r") for h in handles))
    assert sum(isinstance(x, ClaimedAttempt) for x in claims) == 1
    assert [x.reason for x in claims if not isinstance(x, ClaimedAttempt)] == [
        Reason.ALREADY_OWNED
    ] * 99
    assert len(await repo.list_attempts("r")) == 1


async def test_independent_runs_and_stores():
    repo = InMemoryRunRepository()
    await asyncio.gather(*(create(repo, str(i)) for i in range(30)))
    claims = await race(*(repo.acquire(run_id=str(i)) for i in range(30)))
    assert len({c.ownership.ownership_id for c in claims}) == 30
    assert all(c.ownership.attempt == 1 for c in claims)
    with pytest.raises(RunNotFound):
        await InMemoryRunRepository().get("1")


async def test_renewal_and_takeover(repo, clock):
    await create(repo)
    clock.advance(30)
    first = await repo.acquire(run_id="r", worker_id="w", lease_seconds=2)
    old = first.ownership
    assert first.run.started_at == clock.now()
    clock.advance(1)
    refreshed = await repo.renew(old, lease_seconds=3)
    assert await repo.renew(old, lease_seconds=1) == refreshed
    assert refreshed.ownership_id == old.ownership_id
    clock.advance(2.999999)
    assert (await repo.check_ownership(old)).ownership == refreshed
    clock.advance(0.000001)
    renewal, second = await race(
        repo.renew(old, lease_seconds=3), repo.acquire(run_id="r", worker_id="w")
    )
    assert isinstance(renewal, RunOwnershipLost)
    assert second.run.last_attempt == 2
    assert second.run.deadline_at == first.run.deadline_at
    assert second.run.started_at == first.run.started_at
    assert second.ownership.ownership_id != old.ownership_id
    forged = old.model_copy(update={"attempt": 2})
    for owner in (old, forged):
        with pytest.raises(RunOwnershipLost):
            await repo.release(owner)
    late, current = await race(
        repo.finalize(old, outcome=WorkflowFailed(failure=FAILURE)),
        repo.finalize(second.ownership, outcome=SUCCESS),
    )
    assert isinstance(late, RunOwnershipLost)
    assert current.status is Status.COMPLETED
    history = await repo.list_attempts("r")
    assert [a.outcome for a in history] == [Outcome.OWNERSHIP_LOST, Outcome.FINISHED]
    assert history[0].ended_at == history[1].started_at


async def test_expiry_before_takeover(repo, clock):
    old = await start(repo, lease=2)
    clock.advance(2)
    for op in (
        repo.check_ownership(old),
        repo.renew(old, lease_seconds=3),
        repo.release(old),
        repo.finalize(old, outcome=SUCCESS),
    ):
        with pytest.raises(RunOwnershipLost):
            await op
    assert (await repo.request_cancel("r")).status is Status.CANCELLED
    assert (await repo.list_attempts("r"))[0].outcome is Outcome.OWNERSHIP_LOST


async def test_duplicate_completion(repo):
    owner = await start(repo)
    outcomes = await race(*(repo.finalize(owner, outcome=SUCCESS) for _ in range(20)))
    assert sum(isinstance(x, RunOwnershipLost) for x in outcomes) == 19
    assert (await repo.get("r")).status is Status.COMPLETED
    assert (await repo.acquire(run_id="r")).reason is Reason.TERMINAL
    assert (await repo.request_cancel("r")).cancel_requested_at is None


@pytest.mark.parametrize("cancel_first", [True, False])
async def test_cancel_finish_race(repo, cancel_first):
    owner = await start(repo)
    ops = [repo.request_cancel("r"), repo.finalize(owner, outcome=SUCCESS)]
    if not cancel_first:
        ops.reverse()
    results = await race(*ops)
    cancel, finish = results if cancel_first else reversed(results)
    expected = Status.CANCELLED if cancel.status is Status.RUNNING else Status.COMPLETED
    assert finish.status is expected
    assert await repo.get("r") == finish


@pytest.mark.parametrize(
    "when,expected", [(9.999999, Status.CANCELLED), (10, Status.TIMED_OUT)]
)
async def test_cancel_boundary_and_release(repo, clock, when, expected):
    owner = await start(repo)
    clock.advance(when)
    first = await repo.request_cancel("r")
    clock.advance(1)
    assert (
        await repo.request_cancel("r")
    ).cancel_requested_at == first.cancel_requested_at
    assert (await repo.check_ownership(owner)).run == first
    assert (await repo.release(owner)).status is expected
    assert (await repo.list_attempts("r"))[0].outcome is Outcome.FINISHED


async def test_cancel_queued(repo):
    await create(repo)
    cancelled = await repo.request_cancel("r")
    assert cancelled.status is Status.CANCELLED and cancelled.last_attempt == 0
    assert await repo.list_attempts("r") == ()


@pytest.mark.parametrize(
    "reason", [Outcome.RELEASED, Outcome.EXECUTION_FAILED, Outcome.TERMINATED]
)
async def test_release_reacquire(repo, clock, reason):
    owner = await start(repo, timeout=None)
    released = await repo.release(owner, outcome=reason)
    assert released.status is Status.RUNNING
    clock.advance(30)
    claim = await repo.acquire(run_id="r")
    assert claim.run.deadline_at is None
    assert claim.run.last_attempt == 2
    assert (await repo.list_attempts("r"))[0].outcome is reason
    failure = await repo.finalize(
        claim.ownership, outcome=WorkflowFailed(failure=FAILURE)
    )
    assert failure.failure == FAILURE
    assert (await repo.list_attempts("r"))[-1].error_code == FAILURE.code


async def test_management_boundary(repo, clock, store):
    await start(repo, lease=2)
    manager = store.management_repository()
    with pytest.raises(InvalidRunTransition):
        await manager.finalize_unowned("r", failure=FAILURE)
    clock.advance(10)
    with pytest.raises(PermissionError):
        await repo.finalize_unowned("r", failure=FAILURE)
    assert (await repo.acquire(run_id="r")).reason is Reason.DEADLINE_EXPIRED
    timed_out = await manager.finalize_unowned("r", failure=FAILURE)
    assert timed_out.status is Status.TIMED_OUT and timed_out.failure is None
    assert await manager.finalize_unowned("r") == timed_out
    assert len(await repo.list_attempts("r")) == 1
    await create(repo, "queued")
    with pytest.raises(InvalidRunTransition):
        await manager.finalize_unowned("queued")
    assert (
        await manager.finalize_unowned("queued", failure=FAILURE)
    ).failure == FAILURE
    assert await repo.list_attempts("queued") == ()


@pytest.mark.parametrize("invalid", [0, True, float("inf"), 1e-9, -1])
async def test_invalid_grant_no_partial_write(repo, invalid):
    before = await create(repo)
    with pytest.raises(ValueError):
        await repo.acquire(run_id="r", lease_seconds=invalid)
    assert await repo.get("r") == before
    assert await repo.list_attempts("r") == ()


async def test_invalid_updates_preserve_grant(repo):
    owner = await start(repo)
    before = await repo.check_ownership(owner)
    with pytest.raises(InvalidRunTransition):
        await repo.release(owner, outcome=Outcome.FINISHED)
    with pytest.raises(ValidationError):
        await repo.release(owner, error_code=" ")
    with pytest.raises(InvalidRunTransition):
        await repo.finalize(owner, outcome=None)
    with pytest.raises(InvalidRunTransition):
        await repo.renew(owner, lease_seconds=30)
    with pytest.raises(RunOwnershipLost):
        await repo.check_ownership(owner.model_copy(update={"ownership_id": uuid4()}))
    assert await repo.check_ownership(owner) == before


async def test_clock_reversal_refuses_write(repo, clock):
    owner = await start(repo)
    clock.advance(-1)
    with pytest.raises(RunRepositoryUnavailable):
        await repo.finalize(owner, outcome=SUCCESS)
    clock.advance(1)
    assert (await repo.check_ownership(owner)).ownership == owner


async def test_management_cannot_displace_concurrent_grant(repo, store):
    await create(repo)
    manager = store.management_repository()
    assert store.management_repository() is manager
    with pytest.raises(PermissionError):
        await repo.finalize_unowned("r", failure=FAILURE)
    claim, result = await race(
        repo.acquire(run_id="r"), manager.finalize_unowned("r", failure=FAILURE)
    )
    if isinstance(claim, ClaimedAttempt):
        assert isinstance(result, InvalidRunTransition)
        assert (await repo.check_ownership(claim.ownership)).run == claim.run
    else:
        assert claim.reason is Reason.TERMINAL
        assert result.status is Status.FAILED
        assert await repo.list_attempts("r") == ()


async def test_unowned_cancel_keeps_first_request_and_closes_expired_history(
    repo, clock, store
):
    await start(repo, lease=3)
    first = await repo.request_cancel("r")
    clock.advance(11)
    rejection = await repo.acquire(run_id="r")
    assert rejection.reason is Reason.CANCEL_REQUESTED
    terminal = await store.management_repository().finalize_unowned("r")
    assert terminal.status is Status.CANCELLED
    assert terminal.cancel_requested_at == first.cancel_requested_at
    assert [a.outcome for a in await repo.list_attempts("r")] == [
        Outcome.OWNERSHIP_LOST
    ]


async def test_takeover_validation_failure_preserves_entire_previous_snapshot(
    repo, clock
):
    await start(repo, lease=1)
    initial = await repo.get("r"), await repo.list_attempts("r")
    clock.advance(1)
    with pytest.raises(ValidationError):
        await repo.acquire(run_id="r", worker_id=" ")
    assert (await repo.get("r"), await repo.list_attempts("r")) == initial
    assert (await repo.acquire(run_id="r")).ownership.attempt == 2


async def test_expired_deadline_with_live_lease_allows_only_cleanup(repo, clock):
    owner = await start(repo, lease=20)
    clock.advance(10)
    sample = await repo.check_ownership(owner)
    assert sample.run.deadline_at == sample.authority_now
    end = await repo.finalize(owner, outcome=WorkflowFailed(failure=FAILURE))
    assert end.status is Status.TIMED_OUT and end.failure is None
    assert (await repo.list_attempts("r"))[0].error_code is None


async def test_cross_event_loop_refused(repo):
    await create(repo)
    with pytest.raises(RuntimeError, match="another event loop"):
        await asyncio.to_thread(asyncio.run, repo.get("r"))


async def test_waiter_samples_time_after_entering_lock(repo, store, clock):
    owner = await start(repo, lease=1)
    async with store._boundary():
        waiting = asyncio.create_task(repo.renew(owner, lease_seconds=10))
        await asyncio.sleep(0)
        assert not waiting.done()
        clock.advance(1)
    with pytest.raises(RunOwnershipLost):
        await waiting
