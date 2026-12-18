"""Only use randomly named schemas in the explicitly selected test database."""

import asyncio
from uuid import uuid4

import pytest

pytest.importorskip("psycopg")
pytest.importorskip("psycopg_pool")

from psycopg import errors, sql
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from ai_read_harness.exceptions import ConfigurationError
from ai_read_harness.storage.postgres import PostgresStore, SchemaMismatch
from ai_read_harness.storage.postgres import schema as migrations


@pytest.mark.parametrize(
    "schema", ["", " ", "a\x00b", "表" * 22, "pg_temp", "information_schema"]
)
def test_invalid_schema(schema):
    with pytest.raises(ConfigurationError):
        PostgresStore.from_pool(AsyncConnectionPool(open=False), schema=schema)


def test_explicit_concurrent_migration_and_isolation(database):
    async def check(store, dsn):
        assert await store.current_version() == 0
        with pytest.raises(SchemaMismatch):
            await store.check_compatibility()
        assert await store.current_version() == 0
        async with PostgresStore.connect(dsn, schema=store.schema) as second:
            assert (
                await asyncio.gather(store.migrate(), second.migrate())
                == [migrations.LATEST] * 2
            )
            await second.check_compatibility()
        assert await store.migrate() == migrations.LATEST
        async with PostgresStore.connect(dsn, schema="other_" + uuid4().hex) as other:
            assert await other.current_version() == 0

    database(check)


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE {} SET checksum = 'changed'",
        "DELETE FROM {}",
        "INSERT INTO {} (version, filename, checksum) VALUES (99999, 'future', 'unknown')",
    ],
)
def test_history_tampering_rejected(database, change):
    async def check(store, dsn):
        await store.migrate()
        async with store.transaction() as cur:
            await cur.execute(
                sql.SQL(change).format(
                    sql.Identifier(store.schema, "schema_migrations")
                )
            )
        for operation in (store.migrate, store.check_compatibility):
            with pytest.raises(SchemaMismatch):
                await operation()

    database(check)


def test_failed_migration_rolls_back_ddl_and_version(database, monkeypatch):
    async def check(store, dsn):
        with monkeypatch.context() as patch:
            patch.setattr(
                migrations,
                "_SCRIPTS",
                migrations._SCRIPTS + (("broken.sql", "broken", "SELECT 1/0"),),
            )
            patch.setattr(migrations, "LATEST", migrations.LATEST + 1)
            with pytest.raises(errors.DivisionByZero):
                await store.migrate()
        assert await store.current_version() == 0
        await store.migrate()
        await store.check_compatibility()

    database(check)


def test_borrowed_pool_transaction_state_and_clock(database):
    async def check(store, dsn):
        async with AsyncConnectionPool(
            dsn,
            min_size=1,
            max_size=1,
            open=False,
            kwargs={"autocommit": True, "row_factory": dict_row},
        ) as pool:
            borrowed = PostgresStore.from_pool(pool, schema=store.schema)
            await borrowed.migrate()
            async with pool.connection() as conn:
                before = await (await conn.execute("SHOW search_path")).fetchone()
            async with borrowed.transaction() as cur:
                await cur.execute("SHOW transaction_isolation")
                assert await cur.fetchone() == ("read committed",)
                first = await borrowed.authority_now(cur)
                await cur.execute("SELECT pg_sleep(0.01)")
                assert await borrowed.authority_now(cur) > first
                assert first.utcoffset().total_seconds() == 0
            async with pool.connection() as conn:
                assert (
                    before == await (await conn.execute("SHOW search_path")).fetchone()
                )
                assert conn.autocommit

    database(check)


def test_cancellation_rolls_back_and_releases_connection(database):
    async def check(store, dsn):
        await store.migrate()
        ready = asyncio.Event()

        async def interrupted():
            async with store.transaction() as cur:
                await cur.execute(
                    sql.SQL("DELETE FROM {}").format(
                        sql.Identifier(store.schema, "schema_migrations")
                    )
                )
                ready.set()
                await asyncio.Future()

        task = asyncio.create_task(interrupted())
        await asyncio.wait_for(ready.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await store.check_compatibility()

    database(check)
