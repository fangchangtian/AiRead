"""Connection ownership and short PostgreSQL transactions for repositories."""

import asyncio
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import TYPE_CHECKING, Self

from psycopg import AsyncCursor
from psycopg.rows import tuple_row
from psycopg_pool import AsyncConnectionPool

from ai_read_harness.exceptions import ConfigurationError

from .schema import LATEST, SchemaMismatch, inspect_schema, migrate_schema

if TYPE_CHECKING:
    from ai_read_harness.tools.repository import ToolVerifier

    from .runs import PostgresRunRepository


class PostgresStore:
    def __init__(
        self,
        pool: AsyncConnectionPool,
        *,
        schema: str = "harness",
        tool_verifier: "ToolVerifier | None" = None,
    ):
        if (
            not schema.strip()
            or "\x00" in schema
            or len(schema.encode()) > 63
            or schema.lower().startswith("pg_")
            or schema.lower() == "information_schema"
        ):
            raise ConfigurationError("Invalid PostgreSQL schema name")
        self._pool = pool
        self._tool_verifier = tool_verifier
        self._schema = schema
        self._manager: "PostgresRunRepository | None" = None

    def management_repository(self) -> "PostgresRunRepository":
        """Host only. Never provide this handle to a Workflow."""
        from .runs import PostgresRunRepository

        if self._manager is None:
            self._manager = PostgresRunRepository(self)
        return self._manager

    @property
    def schema(self) -> str:
        return self._schema

    @classmethod
    def from_pool(
        cls,
        pool: AsyncConnectionPool,
        *,
        schema: str = "harness",
        tool_verifier: "ToolVerifier | None" = None,
    ) -> Self:
        """Borrow an open pool. Its creator retains responsibility for closing it."""
        return cls(pool, schema=schema, tool_verifier=tool_verifier)

    @classmethod
    @asynccontextmanager
    async def connect(
        cls,
        dsn: str,
        *,
        schema: str = "harness",
        tool_verifier: "ToolVerifier | None" = None,
    ) -> AsyncIterator[Self]:
        """Own a pool for this scope. Opening it never migrates the database."""
        if sys.platform == "win32" and isinstance(
            asyncio.get_running_loop(), asyncio.ProactorEventLoop
        ):
            raise ConfigurationError(
                "Use asyncio.SelectorEventLoop with Psycopg on Windows"
            )
        pool = AsyncConnectionPool(dsn, open=False, min_size=1, max_size=8)
        store = cls(pool, schema=schema, tool_verifier=tool_verifier)
        try:
            await pool.open(wait=True)
            yield store
        finally:
            await pool.close()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncCursor]:
        """One repository operation. Never replay a transaction on commit failure."""
        async with self._pool.connection() as conn:
            async with conn.transaction():
                async with conn.cursor(row_factory=tuple_row) as cur:
                    await cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                    await cur.execute("SET LOCAL search_path = pg_catalog")
                    await cur.execute("SET LOCAL TIME ZONE 'UTC'")
                    yield cur

    @staticmethod
    async def authority_now(cur: AsyncCursor) -> datetime:
        """Read after locking the authoritative row, never at transaction start."""
        await cur.execute("SELECT pg_catalog.clock_timestamp()")
        (now,) = await cur.fetchone()
        return now

    async def migrate(self) -> int:
        async with self.transaction() as cur:
            return await migrate_schema(cur, self.schema)

    async def current_version(self) -> int:
        async with self.transaction() as cur:
            return await inspect_schema(cur, self.schema)

    async def check_compatibility(self) -> None:
        if await self.current_version() != LATEST:
            raise SchemaMismatch("Run PostgresStore.migrate() before using this schema")
