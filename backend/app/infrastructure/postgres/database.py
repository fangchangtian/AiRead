"""Separate App pool and explicit, transactional schema installation."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool
from pydantic import SecretStr


class AppSchemaMismatch(RuntimeError):
    pass


async def _check(connection: AsyncConnection, *, upgrading: bool = False) -> int:
    cursor = await connection.execute(
        "SELECT to_regclass('ai_read_app.schema_version'), to_regclass('ai_read_app.tasks')"
    )
    tables = await cursor.fetchone()
    if tables is None or None in tables:
        raise AppSchemaMismatch("Missing App tables")
    cursor = await connection.execute("SELECT version FROM ai_read_app.schema_version")
    versions = await cursor.fetchall()
    if len(versions) != 1 or versions[0][0] not in (
        range(1, 11) if upgrading else (10,)
    ):
        raise AppSchemaMismatch("Unsupported App schema version")
    version = versions[0][0]
    if version >= 10:
        await connection.execute("SELECT shared_book_id FROM ai_read_app.books LIMIT 0")
    if version >= 3:
        cursor = await connection.execute(
            "SELECT to_regclass('ai_read_app.books'), to_regclass('ai_read_app.book_versions'), to_regclass('ai_read_app.book_indexes')"
        )
        if None in await cursor.fetchone():
            raise AppSchemaMismatch("Missing book tables")
    if version >= 4:
        cursor = await connection.execute(
            "SELECT to_regclass('ai_read_app.reading_sessions'), to_regclass('ai_read_app.reading_turns'), to_regclass('ai_read_app.reading_progress')"
        )
        if None in await cursor.fetchone():
            raise AppSchemaMismatch("Missing reading tables")
    if version >= 6:
        cursor = await connection.execute(
            """SELECT count(*) FROM information_schema.columns
            WHERE table_schema='ai_read_app' AND table_name='reading_turns'
              AND column_name IN ('citations','citation_warnings')
              AND data_type='jsonb' AND is_nullable='NO'"""
        )
        if await cursor.fetchone() != (2,):
            raise AppSchemaMismatch("Missing reading citation columns")
    if version >= 9:
        await connection.execute(
            "SELECT token_hash,user_id,expires_at FROM ai_read_app.guests LIMIT 0"
        )
        await connection.execute(
            "SELECT day,reserved_fen,calls FROM ai_read_app.model_budget LIMIT 0"
        )
    if version >= 8:
        cur = await connection.execute("SELECT to_regclass('ai_read_app.highlights')")
        if (await cur.fetchone())[0] is None:
            raise AppSchemaMismatch("Missing highlights")
        await connection.execute(
            "SELECT title,archived FROM ai_read_app.reading_sessions LIMIT 0"
        )
    if version >= 7:
        cur = await connection.execute(
            "SELECT to_regclass('ai_read_app.notebooks'),to_regclass('ai_read_app.task_notes')"
        )
        if None in await cur.fetchone():
            raise AppSchemaMismatch("Missing notebook tables")
        cur = await connection.execute("""SELECT count(*) FROM information_schema.columns
            WHERE table_schema='ai_read_app' AND table_name='reading_turns'
            AND column_name IN ('note_ids','note_revisions') AND data_type='jsonb' AND is_nullable='NO'""")
        if await cur.fetchone() != (2,):
            raise AppSchemaMismatch("Missing note provenance")
    return version


async def migrate_app(url: SecretStr) -> None:
    """Install or upgrade only known App schema versions in a single transaction."""
    async with await AsyncConnection.connect(url.get_secret_value()) as connection:
        await connection.execute("SELECT pg_advisory_xact_lock(734117, 1)")
        cursor = await connection.execute("SELECT to_regnamespace('ai_read_app')")
        if await cursor.fetchone() == (None,):
            sql = Path(__file__).with_name("migrations") / "0001_tasks.sql"
            await connection.execute(sql.read_text(encoding="utf-8"))
        if await _check(connection, upgrading=True) == 1:
            sql = Path(__file__).with_name("migrations") / "0002_handoff.sql"
            await connection.execute(sql.read_text(encoding="utf-8"))
        if await _check(connection, upgrading=True) == 2:
            sql = Path(__file__).with_name("migrations") / "0003_books.sql"
            await connection.execute(sql.read_text(encoding="utf-8"))
        if await _check(connection, upgrading=True) == 3:
            sql = Path(__file__).with_name("migrations") / "0004_reading.sql"
            await connection.execute(sql.read_text(encoding="utf-8"))
        if await _check(connection, upgrading=True) == 4:
            sql = Path(__file__).with_name("migrations") / "0005_reading_scope.sql"
            await connection.execute(sql.read_text(encoding="utf-8"))
        if await _check(connection, upgrading=True) == 5:
            sql = Path(__file__).with_name("migrations") / "0006_reading_citations.sql"
            await connection.execute(sql.read_text(encoding="utf-8"))
        if await _check(connection, upgrading=True) == 6:
            sql = Path(__file__).with_name("migrations") / "0007_notes.sql"
            await connection.execute(sql.read_text(encoding="utf-8"))
        if await _check(connection, upgrading=True) == 7:
            sql = Path(__file__).with_name("migrations") / "0008_workspace.sql"
            await connection.execute(sql.read_text(encoding="utf-8"))
        if await _check(connection, upgrading=True) == 8:
            sql = Path(__file__).with_name("migrations") / "0009_guests.sql"
            await connection.execute(sql.read_text(encoding="utf-8"))
        if await _check(connection, upgrading=True) == 9:
            sql = Path(__file__).with_name("migrations") / "0010_shared_books.sql"
            await connection.execute(sql.read_text(encoding="utf-8"))
        await _check(connection)


@asynccontextmanager
async def open_app_pool(url: SecretStr) -> AsyncIterator[AsyncConnectionPool]:
    async with AsyncConnectionPool(
        url.get_secret_value(), min_size=1, max_size=4, open=False
    ) as pool:
        async with pool.connection() as connection:
            await _check(connection)
        yield pool
