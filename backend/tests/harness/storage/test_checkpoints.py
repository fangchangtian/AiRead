import asyncio
from contextlib import asynccontextmanager
from uuid import uuid1, uuid4

import pytest
from ai_read_harness.agent.state import dump_state, initial_state, restore_state
from ai_read_harness.checkpoints import (
    CheckpointConflict,
    CheckpointPayload,
    CheckpointRef,
    CheckpointScope,
    CheckpointSnapshot,
    InvalidCheckpoint,
    RecoveryResourceMissing,
    WorkflowIdentity,
)
from ai_read_harness.run.exceptions import (
    RunCancellationRequested,
    RunOwnershipLost,
    RunRepositoryUnavailable,
)
from ai_read_harness.workflows.inputs import EncodedWorkflowInput
from pydantic import ValidationError

W = CheckpointScope.WORKFLOW
A = CheckpointScope.AGENT
DATA = CheckpointPayload(format="binary", version="1", data=b"\xff\x00test")
OTHER = CheckpointPayload(format="binary", version="1", data=b"other")


async def start(runs, *, with_input=True, key="r", lease=None):
    args = dict(
        run_id=key,
        workflow=WorkflowIdentity(name="demo", version="1"),
        effective_timeout_seconds=30,
    )
    if with_input:
        await runs.create_with_input(
            **args,
            encoded=EncodedWorkflowInput(codec_version="1", payload={"x": False}),
        )
    else:
        await runs.create(**args)
    owner = (await runs.acquire(run_id=key, lease_seconds=lease)).ownership
    return owner, runs.bind_checkpoints(owner)


def test_scope_and_required_foundation(backend, agent):
    async def check(runs, other):
        owner, repo = await start(runs, with_input=False)
        for scope in (W, A):
            assert await repo.load(scope) is None
            with pytest.raises(RecoveryResourceMissing):
                await repo.commit(
                    scope, commit_id=uuid4(), expected_revision=None, payload=DATA
                )
        args = agent()
        await runs.bind_agent_recovery(owner).commit(**args)
        state = initial_state(args["identity"])
        payload = CheckpointPayload(
            format="agent-state", version="3", data=dump_state(state)
        )
        saved = await repo.commit(
            A, commit_id=uuid4(), expected_revision=None, payload=payload
        )
        assert saved.revision == 1
        head = await other.bind_checkpoints(owner).load(A)
        assert (
            restore_state(head.payload.data, run_id="r", identity=args["identity"])
            == state
        )
        assert await repo.load(W) is None

    backend(check)


def test_scoped_idempotency_and_version_conflicts(backend, agent):
    async def check(runs, other):
        owner, repo = await start(runs)
        await runs.bind_agent_recovery(owner).commit(**agent())
        token = uuid4()
        original = dict(commit_id=token, expected_revision=None, payload=DATA)
        first = await repo.commit(W, **original)
        assert (await repo.commit(A, **original)).revision == 1
        assert await repo.commit(W, **original) == first
        assert await repo.get_commit(W, commit_id=uuid4()) is None
        assert (await repo.load(W)).payload == DATA
        assert CheckpointSnapshot.model_validate_json(
            (await repo.load(W)).model_dump_json()
        ) == await repo.load(W)
        for changes in [
            dict(payload=OTHER),
            dict(expected_revision=1),
            dict(commit_id=uuid4()),
            dict(payload=DATA.model_copy(update={"version": "2"})),
        ]:
            with pytest.raises(CheckpointConflict):
                await repo.commit(W, **(original | changes))
        for changes in [
            dict(commit_id=uuid1()),
            dict(expected_revision=True),
            dict(expected_revision=0),
        ]:
            with pytest.raises(ValidationError):
                await repo.commit(W, **(original | changes))
        second = await repo.commit(
            W, commit_id=uuid4(), expected_revision=1, payload=OTHER
        )
        await runs.release(owner)
        next_owner = (await other.acquire(run_id="r")).ownership
        new = other.bind_checkpoints(next_owner)
        with pytest.raises(RunOwnershipLost):
            await repo.commit(W, **original)
        with pytest.raises(RunOwnershipLost):
            await repo.get_commit(W, commit_id=token)
        assert await new.commit(W, **original) == first
        assert (await new.get_commit(W, commit_id=token)).attempt == 1
        assert (await new.load(W)).ref == second
        assert (await new.load(A)).ref.revision == 1
        assert (
            await new.commit(W, commit_id=uuid4(), expected_revision=2, payload=DATA)
        ).revision == 3
        assert (await new.load(W)).attempt == 2
        await runs.request_cancel("r")
        with pytest.raises(RunCancellationRequested):
            await new.commit(W, **original)

    backend(check)


def test_concurrent_cas_and_duplicate_writers(backend):
    async def check(runs, other):
        owner, a = await start(runs)
        b = other.bind_checkpoints(owner)
        token = uuid4()
        refs = await asyncio.gather(
            *(
                r.commit(W, commit_id=token, expected_revision=None, payload=DATA)
                for r in [a, b] * 4
            )
        )
        assert len(set(refs)) == 1
        results = await asyncio.gather(
            *(
                r.commit(W, commit_id=uuid4(), expected_revision=1, payload=OTHER)
                for r in [a, b] * 4
            ),
            return_exceptions=True,
        )
        assert sum(isinstance(x, CheckpointConflict) for x in results) == 7
        assert sum(isinstance(x, CheckpointRef) for x in results) == 1
        assert (await a.load(W)).ref.revision == 2
        _, isolated = await start(other, key="other")
        assert await isolated.get_commit(W, commit_id=token) is None
        assert (
            await isolated.commit(
                W, commit_id=token, expected_revision=None, payload=DATA
            )
        ).revision == 1
        assert (await isolated.get_commit(W, commit_id=token)).request_digest != (
            await a.get_commit(W, commit_id=token)
        ).request_digest

    backend(check)


def test_corrupt_latest_never_reinitialized(backend):
    async def check(runs, other):
        owner, repo = await start(runs)
        await repo.commit(W, commit_id=uuid4(), expected_revision=None, payload=DATA)
        token = uuid4()
        latest = await repo.commit(
            W, commit_id=token, expected_revision=1, payload=OTHER
        )
        store = runs._store
        if hasattr(store, "_checkpoints"):
            series = store._checkpoints[latest.key]
            series.head = series.head.model_copy(update={"payload": DATA})
        else:
            from psycopg import sql

            async with store.transaction() as cur:
                await cur.execute(
                    sql.SQL("UPDATE {} SET payload=%s").format(
                        sql.Identifier(store.schema, "checkpoint_heads")
                    ),
                    (DATA.data,),
                )
        with pytest.raises(InvalidCheckpoint):
            await repo.load(W)
        with pytest.raises(InvalidCheckpoint):
            await repo.commit(W, commit_id=uuid4(), expected_revision=2, payload=DATA)

    backend(check)


def test_postgres_rollback_lost_ack_and_reconnect(database, monkeypatch):
    from ai_read_harness.storage.postgres import PostgresRunRepository, PostgresStore
    from psycopg import OperationalError, sql

    async def check(store, dsn):
        await store.migrate()
        owner, repo = await start(PostgresRunRepository(store))
        table = sql.Identifier(store.schema, "checkpoint_heads")
        token = uuid4()
        args = dict(commit_id=token, expected_revision=None, payload=DATA)
        async with store.transaction() as cur:
            await cur.execute(
                sql.SQL(
                    "ALTER TABLE {} ADD CONSTRAINT reject_head CHECK(false)"
                ).format(table)
            )
        with pytest.raises(RunRepositoryUnavailable):
            await repo.commit(W, **args)
        assert await repo.get_commit(W, commit_id=token) is None
        assert await repo.load(W) is None
        async with store.transaction() as cur:
            await cur.execute(
                sql.SQL("ALTER TABLE {} DROP CONSTRAINT reject_head").format(table)
            )
        transaction = store.transaction

        @asynccontextmanager
        async def lost_ack():
            async with transaction() as cur:
                yield cur
            raise OperationalError("test lost confirmation")

        with monkeypatch.context() as patch:
            patch.setattr(store, "transaction", lost_ack)
            with pytest.raises(RunRepositoryUnavailable):
                await repo.commit(W, **args)
        async with PostgresStore.connect(dsn, schema=store.schema) as second:
            new = PostgresRunRepository(second).bind_checkpoints(owner)
            receipt = await new.get_commit(W, commit_id=token)
            assert receipt.ref == await new.commit(W, **args)
            assert (await new.load(W)).ref.revision == 1
        async with store.transaction() as cur:
            await cur.execute(sql.SQL("DELETE FROM {}").format(table))
        with pytest.raises(InvalidCheckpoint):
            await repo.load(W)

    database(check)


def test_expired_lease_rejects_write_without_consuming_revision(backend):
    async def check(runs, other):
        _, repo = await start(runs, lease=0.01)
        await asyncio.sleep(0.04)
        args = dict(commit_id=uuid4(), expected_revision=None, payload=DATA)
        with pytest.raises(RunOwnershipLost):
            await repo.commit(W, **args)
        successor = (await other.acquire(run_id="r")).ownership
        new = other.bind_checkpoints(successor)
        assert await new.load(W) is None
        assert (await new.commit(W, **args)).revision == 1

    backend(check)


def test_latest_requires_valid_foundation(backend):
    async def check(runs, other):
        owner, repo = await start(runs)
        await repo.commit(W, commit_id=uuid4(), expected_revision=None, payload=DATA)
        store = runs._store
        if hasattr(store, "_workflow_inputs"):
            del store._workflow_inputs["r"]
        else:
            from psycopg import sql

            async with store.transaction() as cur:
                await cur.execute(
                    sql.SQL("DELETE FROM {} WHERE run_id='r'").format(
                        sql.Identifier(store.schema, "workflow_inputs")
                    )
                )
        with pytest.raises(RecoveryResourceMissing):
            await other.bind_checkpoints(owner).load(W)

    backend(check)


def test_valid_older_head_is_not_a_fallback(database):
    from ai_read_harness.storage.postgres import PostgresRunRepository
    from psycopg import sql

    async def check(store, dsn):
        await store.migrate()
        _, repo = await start(PostgresRunRepository(store))
        await repo.commit(W, commit_id=uuid4(), expected_revision=None, payload=DATA)
        first = await repo.load(W)
        await repo.commit(W, commit_id=uuid4(), expected_revision=1, payload=OTHER)
        async with store.transaction() as cur:
            await cur.execute(
                sql.SQL("""
                UPDATE {} SET revision=1, commit_id=%s, committed_at=%s,
                              payload=%s, content_digest=%s WHERE run_id='r'
            """).format(sql.Identifier(store.schema, "checkpoint_heads")),
                (
                    first.commit_id,
                    first.committed_at,
                    first.payload.data,
                    first.content_digest,
                ),
            )
        with pytest.raises(InvalidCheckpoint):
            await repo.load(W)

    database(check)


def test_reject_pickle():
    with pytest.raises(ValidationError):
        CheckpointPayload(format="python-pickle", version="1", data=b"")
