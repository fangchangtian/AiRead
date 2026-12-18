import asyncio
from contextlib import asynccontextmanager

import pytest

pytest.importorskip("psycopg")
pytest.importorskip("psycopg_pool")

from psycopg import OperationalError, sql

from ai_read_harness.assembly import postgres_runtime
from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.run.attempt import RunAttemptOutcome
from ai_read_harness.run.exceptions import RunOwnershipLost, RunRepositoryUnavailable
from ai_read_harness.run.lifecycle import RunStatus as Status
from ai_read_harness.run.models import RunOptions
from ai_read_harness.run.operations import WorkflowSucceeded
from ai_read_harness.run.policy import RunPolicy
from ai_read_harness.run.service import RunService
from ai_read_harness.storage.postgres import (
    PostgresRunRepository,
    PostgresStore,
    SchemaMismatch,
)
from ai_read_harness.storage.postgres import schema as migrations

IDENTITY = WorkflowIdentity(name="echo", version="1")


def test_upgrade_preserves_existing_migration_history(database, monkeypatch):
    async def check(store, dsn):
        async def first_entry():
            async with store.transaction() as cur:
                await cur.execute(
                    sql.SQL("SELECT * FROM {} WHERE version=1").format(
                        sql.Identifier(store.schema, "schema_migrations")
                    )
                )
                return await cur.fetchone()

        with monkeypatch.context() as patch:
            patch.setattr(migrations, "_SCRIPTS", migrations._SCRIPTS[:1])
            patch.setattr(migrations, "LATEST", 1)
            assert await store.migrate() == 1
        original = await first_entry()
        with pytest.raises(SchemaMismatch):
            await postgres_runtime(store=store)
        assert await store.current_version() == 1
        await store.migrate()
        assert original == await first_entry()
        runtime = await postgres_runtime(store=store)
        assert (await create(runtime.repository)).status is Status.QUEUED

    database(check)


class Echo:
    identity = IDENTITY

    async def run(self, input, *, context):
        await context.ensure_active()
        return input


async def create(repo):
    return await repo.create(
        run_id="r", workflow=IDENTITY, effective_timeout_seconds=60
    )


def test_runtime_requires_explicit_migration_and_survives_pool_restart(database):
    async def check(store, dsn):
        with pytest.raises(SchemaMismatch):
            await postgres_runtime(store=store)
        assert await store.current_version() == 0
        await store.migrate()
        async with PostgresStore.connect(dsn, schema=store.schema) as first:
            runtime = await postgres_runtime(store=first)
            service = RunService(runtime=runtime)
            result = await service.run(workflow=Echo(), input={"name": "测试"})
            assert result.output == {"name": "测试"}
        with pytest.raises(RunRepositoryUnavailable):
            await service.get(result.run_id)
        runtime = await postgres_runtime(store=store)
        assert (await runtime.repository.get(result.run_id)).status is Status.COMPLETED
        (attempt,) = await runtime.repository.list_attempts(result.run_id)
        assert attempt.outcome is RunAttemptOutcome.FINISHED
        await create(runtime.repository)
        claim = await runtime.repository.acquire(run_id="r")
        assert claim.lease_seconds == 30
        assert (
            claim.ownership.lease_until - claim.run.started_at
        ).total_seconds() == 30

    database(check)


def test_runtime_renews_short_lease_and_honors_cancel(database):
    async def check(store, dsn):
        await store.migrate()
        runtime = await postgres_runtime(store=store)
        service = RunService(runtime=runtime, policy=RunPolicy(lease_seconds=0.6))
        entered = asyncio.Event()

        class Waiting(Echo):
            async def run(self, input, *, context):
                entered.set()
                await asyncio.Future()

        task = asyncio.create_task(
            service.run(workflow=Waiting(), input=None, options=RunOptions(run_id="r"))
        )
        await asyncio.wait_for(entered.wait(), 5)
        async with PostgresStore.connect(dsn, schema=store.schema) as other:
            observer = RunService(runtime=await postgres_runtime(store=other))
            await asyncio.sleep(0.8)
            async with other.transaction() as cur:
                await cur.execute(
                    sql.SQL(
                        "SELECT lease_until - started_at FROM {} WHERE run_id='r'"
                    ).format(sql.Identifier(store.schema, "run_attempts"))
                )
                (duration,) = await cur.fetchone()
                assert duration.total_seconds() > 0.6
            assert (await observer.cancel("r")).status is Status.RUNNING
            result = await asyncio.wait_for(task, 5)
            assert result.status is Status.CANCELLED
            assert (await observer.get("r")).status is Status.CANCELLED

    database(check)


def test_waiting_for_row_lock_does_not_freeze_lease_clock(database):
    async def check(store, dsn):
        await store.migrate()
        repo = PostgresRunRepository(store)
        await create(repo)
        claim = await repo.acquire(run_id="r", lease_seconds=0.4)
        async with store.transaction() as cur:
            await cur.execute(
                sql.SQL("SELECT run_id FROM {} WHERE run_id='r' FOR UPDATE").format(
                    sql.Identifier(store.schema, "runs")
                )
            )
            late = asyncio.create_task(
                repo.finalize(claim.ownership, outcome=WorkflowSucceeded())
            )
            await asyncio.sleep(0.55)
            assert not late.done()
        with pytest.raises(RunOwnershipLost):
            await late
        next_claim = await repo.acquire(run_id="r")
        assert next_claim.ownership.attempt == 2

    database(check)


def test_insert_failure_rolls_back_run_and_attempt(database):
    async def check(store, dsn):
        await store.migrate()
        repo = PostgresRunRepository(store)
        original = await create(repo)
        async with store.transaction() as cur:
            await cur.execute(
                sql.SQL(
                    "ALTER TABLE {} ADD CONSTRAINT test_fail CHECK (worker_id IS NULL)"
                ).format(sql.Identifier(store.schema, "run_attempts"))
            )
        with pytest.raises(RunRepositoryUnavailable):
            await repo.acquire(run_id="r", worker_id="blocked")
        assert await repo.get("r") == original
        assert await repo.list_attempts("r") == ()
        assert (await repo.acquire(run_id="r")).ownership.attempt == 1

    database(check)


def test_lost_commit_ack_reads_back_without_rerunning_workflow(database, monkeypatch):
    async def check(store, dsn):
        await store.migrate()
        runtime = await postgres_runtime(store=store)
        transaction = store.transaction
        ack_lost = False
        calls = 0

        @asynccontextmanager
        async def interrupted():
            nonlocal ack_lost
            async with transaction() as cur:
                yield cur
                wrote_terminal = cur.statusmessage == "UPDATE 1"
            if wrote_terminal and not ack_lost:
                ack_lost = True
                raise OperationalError("test: connection lost after commit")

        class Count(Echo):
            async def run(self, input, *, context):
                nonlocal calls
                calls += 1
                return input

        monkeypatch.setattr(store, "transaction", interrupted)
        result = await RunService(runtime=runtime).run(workflow=Count(), input=42)
        assert ack_lost and calls == 1
        assert result.output == 42
        assert (await runtime.repository.get(result.run_id)).status is Status.COMPLETED

    database(check)
