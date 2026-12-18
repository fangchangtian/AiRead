import asyncio
from uuid import uuid4

import pytest

from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.contracts import same_contracts
from ai_read_harness.run.exceptions import (
    InvalidRunTransition,
    RunOwnershipLost,
    RunCancellationRequested,
)
from ai_read_harness.run.operations import WorkflowSucceeded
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
TIMEOUT = ToolAttemptOutcome(status=Attempt.TIMED_OUT, error_code="TIMEOUT")


@pytest.fixture(params=["memory", "postgres"])
def backend(request):
    if request.param == "memory":

        def execute(check, verify=None):
            store = MemoryStore(tool_verifier=verify)
            asyncio.run(
                check(
                    InMemoryRunRepository(store),
                    InMemoryRunRepository(store),
                    store.management_repository(),
                )
            )
    else:
        database = request.getfixturevalue("database")

        def execute(check, verify=None):
            async def case(store, dsn):
                from ai_read_harness.storage.postgres import (
                    PostgresRunRepository,
                    PostgresStore,
                )

                await store.migrate()
                async with PostgresStore.connect(
                    dsn, schema=store.schema, tool_verifier=verify
                ) as other:
                    await check(
                        PostgresRunRepository(store),
                        PostgresRunRepository(other),
                        other.management_repository(),
                    )

            database(case)

    return execute


def intent(key="a", run_id="r"):
    return ToolExecutionIntent(
        run_id=run_id,
        call_id=key,
        tool_name="demo__read",
        arguments={"values": [False, 0, 1.0, 1e22, -0.0, "中文"]},
        idempotency_key=key,
        retry_policy=RetryPolicy.VERIFY_FIRST,
    )


async def start(runs, limit=1, run_id="r"):
    await runs.create(
        run_id=run_id,
        workflow=WorkflowIdentity(name="test", version="1"),
        effective_timeout_seconds=60,
    )
    owner = (await runs.acquire(run_id=run_id)).ownership
    return owner, await runs.bind_tools(owner, max_parallel_tools=limit)


def test_concurrent_registration_intent_and_replay(backend):
    async def check(runs, other, manager):
        owner, a = await start(runs)
        b = await other.bind_tools(owner, max_parallel_tools=1)
        pending = await asyncio.gather(
            *(repo.register(intent()) for repo in [a, b] * 4)
        )
        assert len({p.record.execution_id for p in pending}) == 1
        bad = intent()
        bad.arguments["values"][0] = 0
        with pytest.raises(ToolExecutionConflict):
            await b.register(bad)
        with pytest.raises(ToolExecutionConflict):
            await b.register(
                intent().model_copy(update={"idempotency_key": "different"})
            )
        claims = await asyncio.gather(
            *(repo.claim(pending[0]) for repo in [a, b] * 4), return_exceptions=True
        )
        assert sum(isinstance(c, ToolExecutionConflict) for c in claims) == 7
        active = await a.get("a")
        done = await b.settle(active, SUCCESS)
        assert done.record.status is Status.SUCCEEDED and done.record.result is None
        await runs.release(owner)
        successor = (await other.acquire(run_id="r")).ownership
        new = await other.bind_tools(successor, max_parallel_tools=1)
        assert same_contracts([await new.register(intent())], [done])
        assert len(await new.list_attempts("a")) == 1
        _, isolated = await start(other, run_id="other")
        assert (
            await isolated.register(intent(run_id="other"))
        ).record.execution_id != done.record.execution_id

    backend(check)


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_running_and_unknown_share_atomic_capacity(backend, limit):
    async def check(runs, other, manager):
        owner, a = await start(runs, limit)
        b = await other.bind_tools(owner, max_parallel_tools=limit)
        pending = [await a.register(intent(str(i))) for i in range(8)]
        claims = await asyncio.gather(
            *(repo.claim(p) for repo, p in zip([a, b] * 4, pending))
        )
        active = [c for c in claims if c is not None]
        assert len(active) == limit
        waiting = pending[claims.index(None)]
        unknown = await b.settle(active[0], TIMEOUT)
        assert await a.claim(waiting) is None
        assert not await a.list_attempts(waiting.record.call_id)
        with pytest.raises(ToolOutcomeUnknown):
            await a.reconcile(unknown)
        assert (await b.cancel_waiting(waiting)).record.status is Status.CANCELLED
        assert len(await a.list_unresolved()) == 7
        await runs.request_cancel("r")
        with pytest.raises(RunCancellationRequested):
            await b.register(intent("late"))

    backend(check)


def test_takeover_preserves_history_and_rechecks_evidence(backend):
    async def verify(snapshot):
        assert await repo.get("a") == snapshot
        return ToolResolution(
            attempt_id=snapshot.latest.attempt_id, outcome=Status.RETRYING
        )

    repo = None

    async def check(runs, other, manager):
        nonlocal repo
        owner, a = await start(runs)
        first = await a.claim(await a.register(intent()))
        await runs.release(owner)
        successor = (await other.acquire(run_id="r")).ownership
        with pytest.raises(ToolExecutionConflict):
            await other.bind_tools(successor, max_parallel_tools=3)
        repo = await other.bind_tools(successor, max_parallel_tools=1)
        with pytest.raises(RunOwnershipLost):
            await a.settle(first, SUCCESS)
        with pytest.raises(ToolExecutionConflict):
            await repo.settle(first, SUCCESS)
        lost = await repo.mark_lost(first)
        assert lost.latest.finished_at is None
        retry = await asyncio.wait_for(repo.reconcile(lost), 3)
        second = await repo.claim(retry)
        result = await repo.settle(
            second,
            ToolAttemptOutcome(status=Attempt.SUCCEEDED, result=[False, 0, "ok"]),
        )
        assert same_contracts([await repo.get("a")], [result])
        history = await repo.list_attempts("a")
        assert [(a.run_attempt, a.attempt_no, a.status) for a in history] == [
            (1, 1, Attempt.UNKNOWN),
            (2, 2, Attempt.SUCCEEDED),
        ]
        assert not await repo.list_unresolved()

    backend(check, verify)


def test_authority_lost_while_verifying(backend):
    release = None

    async def verify(snapshot):
        await release()
        return ToolResolution(
            attempt_id=snapshot.latest.attempt_id, outcome=Status.SUCCEEDED
        )

    async def check(runs, other, manager):
        nonlocal release
        owner, a = await start(runs)
        b = await other.bind_tools(owner, max_parallel_tools=1)
        unknown = await a.settle(await a.claim(await a.register(intent())), TIMEOUT)

        async def release():
            await runs.release(owner)

        with pytest.raises(RunOwnershipLost):
            await asyncio.wait_for(b.reconcile(unknown), 3)
        new = await runs.bind_tools(
            (await runs.acquire(run_id="r")).ownership, max_parallel_tools=1
        )
        assert await new.get("a") == unknown

    backend(check, verify)


def test_terminal_verification_no_reopen_or_replay(backend):
    mode = "missing"

    async def verify(snapshot):
        assert snapshot.latest.status is Attempt.UNKNOWN
        if mode == "missing":
            return None
        return ToolResolution(
            attempt_id=uuid4() if mode == "wrong" else snapshot.latest.attempt_id,
            outcome=Status.RETRYING if mode == "retry" else Status.SUCCEEDED,
        )

    async def check(runs, other, manager):
        nonlocal mode
        owner, a = await start(runs)
        await a.claim(await a.register(intent()))
        with pytest.raises(PermissionError):
            other.terminal_tools()
        admin = manager.terminal_tools()
        with pytest.raises(InvalidRunTransition):
            await admin.reconcile_terminal_tool("r", "a")
        await runs.request_cancel("r")
        done = await runs.finalize(owner, outcome=WorkflowSucceeded())
        attempts = await runs.list_attempts("r")
        for mode, error in [
            ("missing", ToolOutcomeUnknown),
            ("retry", ToolExecutionConflict),
            ("wrong", ValueError),
        ]:
            with pytest.raises(error):
                await admin.reconcile_terminal_tool("r", "a")
            (unknown,) = await admin.list_unresolved("r")
            assert unknown.record.status is Status.UNKNOWN
        mode = "success"
        saved = await admin.reconcile_terminal_tool("r", "a")
        assert (
            saved.latest == unknown.latest and saved.record.status is Status.SUCCEEDED
        )
        assert not await admin.list_unresolved("r")
        assert await runs.get("r") == done
        assert await runs.list_attempts("r") == attempts

    backend(check, verify)
