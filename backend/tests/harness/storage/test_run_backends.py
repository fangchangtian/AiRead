import asyncio
from uuid import uuid4

import pytest
from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.run.attempt import RunAttemptOutcome as End
from ai_read_harness.run.exceptions import (
    InvalidRunTransition,
    RunAlreadyExists,
    RunNotFound,
    RunOwnershipLost,
)
from ai_read_harness.run.lifecycle import RunStatus as Status
from ai_read_harness.run.operations import (
    AcquireRejectReason,
    WorkflowFailed,
    WorkflowSucceeded,
)
from ai_read_harness.run.ownership import ClaimedAttempt
from ai_read_harness.run.result import RunFailure


async def create(repo, timeout=60):
    return await repo.create(
        run_id="r",
        workflow=WorkflowIdentity(name="测试", version="v1"),
        effective_timeout_seconds=timeout,
    )


def test_competing_claims_and_fenced_history(backend):
    async def check(repo, manager):
        with pytest.raises(RunNotFound):
            await repo.list_attempts("r")
        with pytest.raises(RunNotFound):
            await repo.get("r")
        results = await asyncio.gather(
            *(create(repo) for _ in range(10)), return_exceptions=True
        )
        assert sum(isinstance(r, RunAlreadyExists) for r in results) == 9
        assert await repo.list_attempts("r") == ()
        claims = await asyncio.gather(
            *(
                repo.acquire(run_id="r", worker_id=str(i), lease_seconds=5)
                for i in range(12)
            )
        )
        (first,) = [c for c in claims if isinstance(c, ClaimedAttempt)]
        assert all(
            c is first or c.reason is AcquireRejectReason.ALREADY_OWNED for c in claims
        )
        forged = first.ownership.model_copy(update={"ownership_id": uuid4()})
        with pytest.raises(RunOwnershipLost):
            await repo.finalize(forged, outcome=WorkflowSucceeded())
        with pytest.raises(InvalidRunTransition):
            await manager.finalize_unowned("r", failure=RunFailure.workflow_failed())
        renewed = await repo.renew(first.ownership, lease_seconds=20)
        assert renewed.lease_until > first.ownership.lease_until
        assert (await repo.check_ownership(first.ownership)).ownership == renewed
        await repo.release(
            first.ownership, outcome=End.EXECUTION_FAILED, error_code="lost"
        )
        second = await repo.acquire(run_id="r")
        assert second.run.deadline_at == first.run.deadline_at
        with pytest.raises(RunOwnershipLost):
            await repo.release(first.ownership)
        done = await repo.finalize(second.ownership, outcome=WorkflowSucceeded())
        assert done.status is Status.COMPLETED
        assert await repo.request_cancel("r") == done
        assert (await repo.acquire(run_id="r")).reason is AcquireRejectReason.TERMINAL
        history = await repo.list_attempts("r")
        assert [a.outcome for a in history] == [End.EXECUTION_FAILED, End.FINISHED]
        assert history[0].error_code == "lost"
        assert history[1].ended_at == done.ended_at

    backend(check)


def test_cancel_and_finalize_race(backend):
    async def check(repo, manager):
        await create(repo)
        claim = await repo.acquire(run_id="r")
        cancel, final = await asyncio.gather(
            repo.request_cancel("r"),
            repo.finalize(claim.ownership, outcome=WorkflowSucceeded()),
        )
        assert final.status is (
            Status.CANCELLED if cancel.cancel_requested_at else Status.COMPLETED
        )
        assert await repo.get("r") == final
        assert await manager.finalize_unowned("r") == final

    backend(check)


def test_admin_requires_separate_authority(backend):
    async def check(repo, manager):
        await create(repo, None)
        failure = RunFailure.workflow_failed()
        with pytest.raises(PermissionError):
            await repo.finalize_unowned("r", failure=failure)
        done = await manager.finalize_unowned("r", failure=failure)
        assert done.failure == failure and done.status is Status.FAILED
        assert await repo.get("r") == done
        assert await repo.list_attempts("r") == ()

    backend(check)


def test_expired_attempt_takeover(backend):
    async def check(repo, manager):
        await create(repo)
        old = await repo.acquire(run_id="r", lease_seconds=0.01)
        await asyncio.sleep(0.03)
        new = await manager.acquire(run_id="r")
        assert new.ownership.attempt == 2
        assert new.run.deadline_at == old.run.deadline_at
        assert (await repo.list_attempts("r"))[0].outcome is End.OWNERSHIP_LOST
        with pytest.raises(RunOwnershipLost):
            await repo.renew(old.ownership, lease_seconds=10)
        with pytest.raises(RunOwnershipLost):
            await repo.finalize(old.ownership, outcome=WorkflowSucceeded())
        failure = RunFailure.workflow_failed()
        done = await repo.finalize(
            new.ownership, outcome=WorkflowFailed(failure=failure)
        )
        assert done.failure == failure and await repo.get("r") == done

    backend(check)


def test_deadline_beats_late_cancellation(backend):
    async def check(repo, manager):
        await create(repo, 0.01)
        claim = await repo.acquire(run_id="r")
        await asyncio.sleep(0.03)
        await repo.request_cancel("r")
        done = await repo.release(claim.ownership)
        assert done.status is Status.TIMED_OUT
        assert await repo.get("r") == done

    backend(check)
