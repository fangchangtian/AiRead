"""LangGraph saver bound to one claimed Run in the same PostgreSQL database."""

from contextlib import asynccontextmanager
from uuid import UUID

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from ai_read_harness.run.exceptions import RunCancellationRequested, RunLeaseLost


class RunGraphSaver(BaseCheckpointSaver):
    """Use a pool initialized by AsyncPostgresSaver.setup() before claiming work."""

    def __init__(self, pool: AsyncConnectionPool, run_id: UUID, attempt: int):
        super().__init__()
        self.pool = pool
        self.run_id = run_id
        self.attempt = attempt
        self.reader = AsyncPostgresSaver(pool)

    def _check_thread(self, config):
        if config["configurable"]["thread_id"] not in {f"agent:{self.run_id}", f"reading-run:{self.run_id}"}:
            raise ValueError("Graph checkpoint belongs to another Run")

    @asynccontextmanager
    async def _writer(self, config):
        self._check_thread(config)
        async with self.pool.connection() as conn, conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """SELECT cancel_requested_at, lease_until FROM agent_runs
                       WHERE id = %s AND attempt = %s AND status = 'running' FOR UPDATE""",
                    (self.run_id, self.attempt),
                )
                row = await cur.fetchone()
                if row is None:
                    raise RunLeaseLost()
                # The row lock may have blocked past the lease deadline.
                await cur.execute("SELECT clock_timestamp() AS now")
                clock = await cur.fetchone()
                if row["lease_until"] is None or row["lease_until"] <= clock["now"]:
                    raise RunLeaseLost()
                if row["cancel_requested_at"] is not None:
                    raise RunCancellationRequested()
            yield AsyncPostgresSaver(conn)

    def get_next_version(self, current, channel):
        return self.reader.get_next_version(current, channel)

    async def aget_tuple(self, config):
        self._check_thread(config)
        return await self.reader.aget_tuple(config)

    async def aput(self, config, checkpoint, metadata, new_versions):
        async with self._writer(config) as saver:
            return await saver.aput(config, checkpoint, metadata, new_versions)

    async def aput_writes(self, config, writes, task_id, task_path=""):
        async with self._writer(config) as saver:
            await saver.aput_writes(config, writes, task_id, task_path)
