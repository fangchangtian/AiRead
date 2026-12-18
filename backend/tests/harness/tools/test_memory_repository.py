"""Run authority, atomic allocation, detached snapshots and evidence-based recovery."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.exceptions import ExecutionTimeoutError
from ai_read_harness.run.exceptions import RunCancellationRequested, RunOwnershipLost
from ai_read_harness.storage.memory import InMemoryRunRepository, MemoryStore
from ai_read_harness.tools import (
    RetryPolicy,
    ToolAttemptOutcome,
    ToolAttemptStatus as Attempt,
    ToolExecutionConflict,
    ToolExecutionIntent,
    ToolExecutionStatus as Status,
    ToolOutcomeUnknown,
    ToolResolution,
)

SUCCESS = ToolAttemptOutcome(status=Attempt.SUCCEEDED)
RETRY = ToolAttemptOutcome(status=Attempt.FAILED, error_code="retry", retry=True)
TIMEOUT = ToolAttemptOutcome(status=Attempt.TIMED_OUT, error_code="timeout")


class Clock:
    value = datetime(2026, 1, 1, tzinfo=UTC)

    def now(self):
        return self.value


async def setup_run(limit=3, *, store=None, key="r", lease=None):
    runs = InMemoryRunRepository(store)
    await runs.create(
        run_id=key,
        workflow=WorkflowIdentity(name="test", version="1"),
        effective_timeout_seconds=30,
    )
    owner = (await runs.acquire(run_id=key, lease_seconds=lease)).ownership
    return runs, owner, await runs.bind_tools(owner, max_parallel_tools=limit)


def intent(key="a", *, run="r", policy=RetryPolicy.SAFE):
    return ToolExecutionIntent(
        run_id=run,
        call_id=key,
        tool_name="read__x",
        arguments={"data": [False]},
        idempotency_key=key,
        retry_policy=policy,
    )


@pytest.mark.parametrize("limit", [1, 2, 3])
async def test_atomic_run_capacity_shared_across_handles(limit):
    store = MemoryStore()
    runs, owner, first = await setup_run(limit, store=store)
    second = await runs.bind_tools(owner, max_parallel_tools=limit)
    calls = [await first.register(intent(str(i))) for i in range(10)]
    results = await asyncio.gather(
        *[([first, second][i % 2]).claim(call) for i, call in enumerate(calls)]
    )
    assert sum(item is not None for item in results) == limit
    waiting = calls[results.index(None)]
    assert not await first.list_attempts(waiting.record.call_id)
    active = next(item for item in results if item)
    retry = await second.settle(active, RETRY)
    other = await first.claim(waiting)
    assert await second.claim(retry) is None
    await first.settle(other, SUCCESS)
    assert (await second.claim(retry)).latest.attempt_no == 2
    _, _, isolated = await setup_run(1, store=store, key="different")
    assert await isolated.claim(await isolated.register(intent(run="different")))


async def test_registration_and_claim_conflict():
    _, _, repo = await setup_run()
    pending = await asyncio.gather(*(repo.register(intent()) for _ in range(8)))
    assert len({p.record.execution_id for p in pending}) == 1
    changed = intent()
    changed.arguments["data"][0] = 0
    for bad in (changed, intent(run="other"), intent(policy=RetryPolicy.NEVER)):
        with pytest.raises(ToolExecutionConflict):
            await repo.register(bad)
    results = await asyncio.gather(
        *(repo.claim(p) for p in pending), return_exceptions=True
    )
    assert sum(isinstance(r, ToolExecutionConflict) for r in results) == 7
    assert len(await repo.list_attempts("a")) == 1


async def test_snapshots_isolate_inputs_results_and_history():
    _, _, repo = await setup_run()
    original = intent()
    pending = await repo.register(original)
    original.arguments["data"].append(2)
    pending.record.arguments["data"].append(3)
    (copy,) = await repo.list_unresolved()
    assert copy.record.arguments == {"data": [False]}
    with pytest.raises(ToolExecutionConflict):
        await repo.claim(pending)
    first = await repo.claim(copy)
    retry = await repo.settle(first, RETRY)
    current = await repo.claim(retry)
    with pytest.raises(ToolExecutionConflict):
        await repo.settle(first, SUCCESS)
    outcome = ToolAttemptOutcome(status=Attempt.SUCCEEDED, result={"x": [1]})
    result = await repo.settle(current, outcome)
    outcome.result["x"].append(2)
    result.record.result["x"].append(3)
    assert (await repo.register(intent())).record.result == {"x": [1]}
    read = await repo.get("a")
    read.record.result.clear()
    assert (await repo.get("a")).record.result == {"x": [1]}
    history = await repo.list_attempts("a")
    assert [(a.attempt_no, a.status) for a in history] == [
        (1, Attempt.FAILED),
        (2, Attempt.SUCCEEDED),
    ]
    assert not await repo.list_unresolved()


@pytest.mark.parametrize("limit", [0, 4, True, 1.5, 2])
async def test_invalid_or_conflicting_limit(limit):
    runs, owner, _ = await setup_run(1)
    with pytest.raises((ValueError, ToolExecutionConflict)):
        await runs.bind_tools(owner, max_parallel_tools=limit)


async def test_forged_ownership_and_successor():
    runs, owner, repo = await setup_run(1)
    with pytest.raises(RunOwnershipLost):
        await runs.bind_tools(
            owner.model_copy(update={"ownership_id": uuid4()}), max_parallel_tools=1
        )
    active = await repo.claim(await repo.register(intent()))
    with pytest.raises(ValueError):
        await repo.mark_lost(active)
    await runs.release(owner)
    successor = (await runs.acquire(run_id="r")).ownership
    with pytest.raises(ToolExecutionConflict):
        await runs.bind_tools(successor, max_parallel_tools=2)
    new = await runs.bind_tools(successor, max_parallel_tools=1)
    with pytest.raises(RunOwnershipLost):
        await repo.settle(active, SUCCESS)
    with pytest.raises(ToolExecutionConflict):
        await new.settle(active, SUCCESS)
    lost = await new.mark_lost(active)
    assert lost.record.status is Status.UNKNOWN
    assert lost.latest.finished_at is None and lost.latest.run_attempt == 1
    assert await new.claim(await new.register(intent("b"))) is None
    with pytest.raises(RunOwnershipLost):
        await repo.settle(active, SUCCESS)


async def test_uncertain_calls_reserve_all_slots_without_evidence():
    _, _, repo = await setup_run()
    for key in "abc":
        active = await repo.claim(await repo.register(intent(key)))
        unknown = await repo.settle(active, TIMEOUT)
        assert unknown.record.status is Status.UNKNOWN
        with pytest.raises(ToolOutcomeUnknown):
            await repo.reconcile(unknown)
        with pytest.raises(ToolExecutionConflict):
            await repo.claim(unknown)
    pending = await repo.register(intent("d"))
    assert await repo.claim(pending) is None
    assert len(await repo.list_unresolved()) == 4
    assert (await repo.cancel_waiting(pending)).record.status is Status.CANCELLED
    assert not await repo.list_attempts("d")


@pytest.mark.parametrize("outcome", [Status.SUCCEEDED, Status.FAILED, Status.RETRYING])
async def test_trusted_reconciliation_preserves_history(outcome):
    async def verify(snapshot):
        # Re-enter storage to prove no lock is held while gathering evidence.
        assert await repo.get("a") == snapshot
        return ToolResolution(
            attempt_id=snapshot.latest.attempt_id,
            outcome=outcome,
            error_code="failed" if outcome is Status.FAILED else None,
        )

    _, _, repo = await setup_run(1, store=MemoryStore(tool_verifier=verify))
    active = await repo.claim(
        await repo.register(intent(policy=RetryPolicy.VERIFY_FIRST))
    )
    unknown = await repo.settle(active, TIMEOUT)
    async with asyncio.timeout(2):
        result = await repo.reconcile(unknown)
    assert result.record.status is outcome
    assert await repo.list_attempts("a") == (unknown.latest,)
    assert await repo.claim(await repo.register(intent("b")))


async def test_recheck_authority_after_verification():
    async def verify(snapshot):
        await runs.release(owner)
        await runs.acquire(run_id="r")
        return ToolResolution(
            attempt_id=snapshot.latest.attempt_id, outcome=Status.SUCCEEDED
        )

    runs, owner, repo = await setup_run(store=MemoryStore(tool_verifier=verify))
    active = await repo.claim(await repo.register(intent()))
    unknown = await repo.settle(active, TIMEOUT)
    with pytest.raises(RunOwnershipLost):
        await repo.reconcile(unknown)


async def test_recheck_snapshot_after_concurrent_verification():
    both = asyncio.Barrier(2)

    async def verify(snapshot):
        await both.wait()
        return ToolResolution(
            attempt_id=snapshot.latest.attempt_id, outcome=Status.SUCCEEDED
        )

    _, _, repo = await setup_run(store=MemoryStore(tool_verifier=verify))
    active = await repo.claim(await repo.register(intent()))
    unknown = await repo.settle(active, TIMEOUT)
    async with asyncio.timeout(2):
        results = await asyncio.gather(
            repo.reconcile(unknown), repo.reconcile(unknown), return_exceptions=True
        )
    assert sum(isinstance(r, ToolExecutionConflict) for r in results) == 1
    assert (await repo.get("a")).record.status is Status.SUCCEEDED


async def test_failed_settlement_is_atomic_and_never_policy_prevents_retry():
    async def verify(snapshot):
        return ToolResolution(
            attempt_id=snapshot.latest.attempt_id, outcome=Status.RETRYING
        )

    _, _, repo = await setup_run(1, store=MemoryStore(tool_verifier=verify))
    active = await repo.claim(await repo.register(intent(policy=RetryPolicy.NEVER)))
    waiting = await repo.register(intent("b"))
    for bad in (
        RETRY,
        ToolAttemptOutcome(status=Attempt.FAILED),
        ToolAttemptOutcome(status=Attempt.RUNNING),
    ):
        with pytest.raises(ValueError):
            await repo.settle(active, bad)
        assert await repo.get("a") == active
        assert await repo.list_attempts("a") == (active.latest,)
        assert await repo.claim(waiting) is None
    unknown = await repo.settle(active, TIMEOUT)
    with pytest.raises(ValueError):
        await repo.reconcile(unknown)
    assert await repo.get("a") == unknown
    assert await repo.claim(waiting) is None


async def test_unrelated_receipt_cannot_release_reserved_slot():
    async def verify(snapshot):
        return ToolResolution(attempt_id=uuid4(), outcome=Status.SUCCEEDED)

    _, _, repo = await setup_run(1, store=MemoryStore(tool_verifier=verify))
    active = await repo.claim(await repo.register(intent()))
    unknown = await repo.settle(active, TIMEOUT)
    with pytest.raises(ValueError):
        await repo.reconcile(unknown)
    assert await repo.get("a") == unknown
    assert await repo.claim(await repo.register(intent("b"))) is None


@pytest.mark.parametrize("reason", ["cancel", "expire", "timeout"])
async def test_authority_clock_and_cancellation(reason):
    clock = Clock()
    runs, owner, repo = await setup_run(
        store=MemoryStore(clock=clock), lease=5 if reason == "expire" else None
    )
    pending = await repo.register(intent())
    assert pending.record.created_at == clock.now()
    if reason == "cancel":
        await runs.request_cancel("r")
        error = RunCancellationRequested
    elif reason == "expire":
        clock.value += timedelta(seconds=5)
        error = RunOwnershipLost
    else:
        clock.value += timedelta(seconds=30)
        error = ExecutionTimeoutError
    with pytest.raises(error):
        await repo.claim(pending)
    with pytest.raises(error):
        await repo.register(intent("b"))
    with pytest.raises(error):
        await runs.bind_tools(owner, max_parallel_tools=3)


async def test_renewed_lease_uses_stored_expiry():
    clock = Clock()
    runs, owner, repo = await setup_run(store=MemoryStore(clock=clock), lease=5)
    clock.value += timedelta(seconds=3)
    await runs.renew(owner, lease_seconds=5)
    clock.value += timedelta(seconds=3)
    assert (await repo.register(intent())).record.created_at == clock.now()
