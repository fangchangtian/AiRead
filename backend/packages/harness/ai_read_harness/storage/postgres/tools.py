"""Tool facts are fenced by the same locked parent row as Run acquisition."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Self

from psycopg import AsyncCursor, sql

from ai_read_harness.contracts import Identifier, canonical_json
from ai_read_harness.run.ownership import RunOwnership
from ai_read_harness.tools.exceptions import ToolExecutionConflict
from ai_read_harness.tools.execution import (
    ToolExecution,
    ToolExecutionAttempt,
    ToolExecutionRecord,
)
from ai_read_harness.tools.execution import ToolExecutionStatus as Status
from ai_read_harness.tools.repository import ToolVerifier

from .._runs import authorize
from .._tools import (
    TerminalToolOperations,
    ToolChange,
    ToolOperations,
    require_terminal,
    validate_limit,
)
from .runs import PostgresRunRepository

_ATTEMPT_COLUMNS = sql.SQL("""
    a.attempt_id, a.execution_id, a.run_attempt, a.attempt_no, a.status,
    a.error_code, a.error_message, a.started_at, a.finished_at
""")


@dataclass(frozen=True, slots=True)
class _Tables:
    runs: PostgresRunRepository

    def query(self, text: str) -> sql.Composed:
        schema = self.runs._store.schema
        return sql.SQL(text).format(
            calls=sql.Identifier(schema, "tool_executions"),
            attempts=sql.Identifier(schema, "tool_execution_attempts"),
            runs=self.runs._runs,
            fields=_ATTEMPT_COLUMNS,
        )

    async def read(
        self,
        cur: AsyncCursor,
        run_id: Identifier,
        *,
        call_id: Identifier | None = None,
        call_ids: tuple[str, ...] | None = None,
        terminal: bool = False,
    ) -> list[ToolExecution]:
        # Keep JSON numbers and null intact. Only project the latest attempt.
        statement = self.query("""
            SELECT row_to_json(r)::text, row_to_json(last_attempt)::text
            FROM (
                SELECT execution_id, run_id, call_id, decision_id, step, call_index AS "index",
                    tool_name, arguments, idempotency_key, retry_policy, status, result,
                    error_code, created_at, completed_at
                FROM {calls} WHERE run_id=%s
            ) r LEFT JOIN LATERAL (
                SELECT {fields} FROM {attempts} a WHERE a.execution_id=r.execution_id
                ORDER BY a.attempt_no DESC LIMIT 1
            ) last_attempt ON true
        """)
        if call_id is not None:
            await cur.execute(
                statement + sql.SQL(" WHERE r.call_id=%s"), (run_id, call_id)
            )
        elif call_ids is not None:
            await cur.execute(
                statement + sql.SQL(" WHERE r.call_id = ANY(%s)"),
                (run_id, list(call_ids)),
            )
        else:
            predicate = (
                " WHERE r.status IN ('running','unknown')"
                if terminal
                else " WHERE r.status IN ('pending','running','retrying','unknown')"
            )
            await cur.execute(
                statement + sql.SQL(predicate + " ORDER BY r.created_at,r.call_id"),
                (run_id,),
            )
        return [
            ToolExecution(
                record=ToolExecutionRecord.model_validate_json(record),
                latest=ToolExecutionAttempt.model_validate_json(latest)
                if latest
                else None,
            )
            for record, latest in await cur.fetchall()
        ]

    async def publish(
        self, cur: AsyncCursor, prior: ToolExecution | None, value: ToolExecution
    ) -> None:
        r, a = value.record, value.latest
        if prior is None:
            await cur.execute(
                self.query("""
                INSERT INTO {calls} (execution_id,run_id,call_id,decision_id,step,call_index,
                    tool_name,arguments,idempotency_key,retry_policy,status,created_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s::json,%s,%s,%s,%s)
            """),
                (
                    r.execution_id,
                    r.run_id,
                    r.call_id,
                    r.decision_id,
                    r.step,
                    r.index,
                    r.tool_name,
                    canonical_json(r.arguments),
                    r.idempotency_key,
                    r.retry_policy.value,
                    r.status.value,
                    r.created_at,
                ),
            )
        else:
            await cur.execute(
                self.query("""
                UPDATE {calls} SET status=%s,result=%s::json,error_code=%s,completed_at=%s
                WHERE run_id=%s AND execution_id=%s AND status=%s
            """),
                (
                    r.status.value,
                    canonical_json(r.result) if r.status is Status.SUCCEEDED else None,
                    r.error_code,
                    r.completed_at,
                    r.run_id,
                    r.execution_id,
                    prior.record.status.value,
                ),
            )
        if cur.rowcount != 1:
            raise ToolExecutionConflict("Tool execution changed")
        if a is None or (prior is not None and a == prior.latest):
            return
        if (
            prior is not None
            and prior.latest
            and a.attempt_id == prior.latest.attempt_id
        ):
            await cur.execute(
                self.query("""
                UPDATE {attempts} SET status=%s,error_code=%s,error_message=%s,finished_at=%s
                WHERE execution_id=%s AND attempt_id=%s AND status='running'
            """),
                (
                    a.status.value,
                    a.error_code,
                    a.error_message,
                    a.finished_at,
                    a.execution_id,
                    a.attempt_id,
                ),
            )
        else:
            await cur.execute(
                self.query("""
                INSERT INTO {attempts} (attempt_id,execution_id,run_id,run_attempt,attempt_no,status,started_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s)
            """),
                (
                    a.attempt_id,
                    a.execution_id,
                    r.run_id,
                    a.run_attempt,
                    a.attempt_no,
                    a.status.value,
                    a.started_at,
                ),
            )
        if cur.rowcount != 1:
            raise ToolExecutionConflict("Tool attempt changed")

    @asynccontextmanager
    async def change(
        self,
        run_id: Identifier,
        call_id: Identifier,
        owner: RunOwnership | None,
        capacity: bool = False,
    ) -> AsyncIterator[ToolChange]:
        async with self.runs._transaction() as cur:
            state = await self.runs._locked_state(cur, run_id)
            if owner is None:
                if not self.runs._can_manage():
                    raise PermissionError("Management handle required")
                require_terminal(state)
            rows = await self.read(cur, run_id, call_id=call_id)
            available = False
            if capacity:
                await cur.execute(
                    self.query("""
                    SELECT max_parallel_tools > (
                        SELECT count(*) FROM {calls} WHERE run_id=%s AND status IN ('running','unknown')
                    ) FROM {runs} WHERE run_id=%s
                """),
                    (run_id, run_id),
                )
                (available,) = await cur.fetchone()
            now = await self.runs._store.authority_now(cur)
            if owner is not None:
                authorize(state, owner, now)
            change = ToolChange(now, rows[0] if rows else None, available)
            yield change
            if change.updated is not None:
                await self.publish(cur, change.current, change.updated)


@dataclass(frozen=True, slots=True, repr=False)
class PostgresToolExecutionRepository(ToolOperations):
    _tables: _Tables
    _owner: RunOwnership

    @classmethod
    async def bind(
        cls,
        runs: PostgresRunRepository,
        ownership: RunOwnership,
        *,
        max_parallel_tools: int,
    ) -> Self:
        validate_limit(max_parallel_tools)
        tables = _Tables(runs)
        async with runs._transaction() as cur:
            state = await runs._locked_state(cur, ownership.run_id)
            authorize(state, ownership, await runs._store.authority_now(cur))
            await cur.execute(
                tables.query("SELECT max_parallel_tools FROM {runs} WHERE run_id=%s"),
                (ownership.run_id,),
            )
            (limit,) = await cur.fetchone()
            if limit is None:
                await cur.execute(
                    tables.query(
                        "UPDATE {runs} SET max_parallel_tools=%s WHERE run_id=%s"
                    ),
                    (max_parallel_tools, ownership.run_id),
                )
            elif limit != max_parallel_tools:
                raise ToolExecutionConflict("Run tool limit already fixed")
        return cls(tables, ownership)

    @property
    def _verifier(self) -> ToolVerifier | None:
        return self._tables.runs._store._tool_verifier

    def _change(self, call_id: Identifier, *, capacity: bool = False):
        return self._tables.change(self._owner.run_id, call_id, self._owner, capacity)

    @asynccontextmanager
    async def _authorized(self) -> AsyncIterator[AsyncCursor]:
        runs = self._tables.runs
        async with runs._transaction() as cur:
            state = await runs._locked_state(cur, self._owner.run_id)
            authorize(state, self._owner, await runs._store.authority_now(cur))
            yield cur

    async def get_many(self, call_ids: tuple[str, ...]) -> dict[str, ToolExecution]:
        async with self._authorized() as cur:
            items = await self._tables.read(cur, self._owner.run_id, call_ids=call_ids)
            return {item.record.call_id: item for item in items}

    async def list_unresolved(self) -> list[ToolExecution]:
        async with self._authorized() as cur:
            return await self._tables.read(cur, self._owner.run_id)

    async def list_attempts(
        self, call_id: Identifier
    ) -> tuple[ToolExecutionAttempt, ...]:
        async with self._authorized() as cur:
            await cur.execute(
                self._tables.query("""
                SELECT row_to_json(history)::text FROM (
                  SELECT {fields} FROM {attempts} a JOIN {calls} c USING (execution_id)
                  WHERE c.run_id=%s AND c.call_id=%s
                ) history ORDER BY attempt_no
            """),
                (self._owner.run_id, call_id),
            )
            return tuple(
                ToolExecutionAttempt.model_validate_json(row[0])
                for row in await cur.fetchall()
            )


@dataclass(frozen=True, slots=True, repr=False)
class TerminalTools(TerminalToolOperations):
    _runs: PostgresRunRepository

    @property
    def _terminal_verifier(self) -> ToolVerifier | None:
        return self._runs._store._tool_verifier

    def _terminal_change(self, run_id: Identifier, call_id: Identifier):
        return _Tables(self._runs).change(run_id, call_id, None)

    async def list_unresolved(self, run_id: Identifier) -> list[ToolExecution]:
        if not self._runs._can_manage():
            raise PermissionError("Management handle required")
        async with self._runs._transaction() as cur:
            require_terminal(await self._runs._locked_state(cur, run_id))
            return await _Tables(self._runs).read(cur, run_id, terminal=True)
