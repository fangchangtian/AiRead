"""Run authority. Every writer locks the parent row before reading the open grant."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ai_read_harness.run.context import RunContext

    from .checkpoints import PostgresCheckpoints
    from .materials import PostgresMaterials
    from .recovery import AgentSnapshots
    from .tools import PostgresToolExecutionRepository, TerminalTools

from psycopg import AsyncCursor, Error, sql
from psycopg.rows import dict_row, tuple_row

from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.contracts import Identifier
from ai_read_harness.run.attempt import RunAttemptOutcome, RunAttemptRecord
from ai_read_harness.run.exceptions import (
    RunAlreadyExists,
    RunNotFound,
    RunRepositoryUnavailable,
)
from ai_read_harness.run.lifecycle import RunStatus
from ai_read_harness.run.models import RunRecord
from ai_read_harness.run.ownership import RunOwnership
from ai_read_harness.run.result import RunFailure
from ai_read_harness.workflows.inputs import EncodedWorkflowInput, WorkflowInputSnapshot

from .._runs import _Change, _RunOperations, _StoredRun
from .store import PostgresStore


def _record(row: dict) -> RunRecord:
    workflow = WorkflowIdentity(
        name=row.pop("workflow_name"), version=row.pop("workflow_version")
    )
    code, message = row.pop("failure_code"), row.pop("failure_message")
    failure = RunFailure(code=code, message=message) if code is not None else None
    return RunRecord(
        workflow=workflow, status=RunStatus(row.pop("status")), failure=failure, **row
    )


class PostgresRunRepository(_RunOperations):
    _default_lease_seconds = 30.0

    def __init__(self, store: PostgresStore):
        self._store = store
        self._runs = sql.Identifier(store.schema, "runs")
        self._attempts = sql.Identifier(store.schema, "run_attempts")

    async def bind_tools(
        self, ownership: RunOwnership, *, max_parallel_tools: int
    ) -> "PostgresToolExecutionRepository":
        from .tools import PostgresToolExecutionRepository

        return await PostgresToolExecutionRepository.bind(
            self, ownership, max_parallel_tools=max_parallel_tools
        )

    def terminal_tools(self) -> "TerminalTools":
        if not self._can_manage():
            raise PermissionError(
                "Independent tool verification requires a host management handle"
            )
        from .tools import TerminalTools

        return TerminalTools(self)

    def _can_manage(self) -> bool:
        return self is self._store._manager

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[AsyncCursor]:
        try:
            async with self._store.transaction() as cur:
                yield cur
        except Error as exc:
            # Includes disconnection during COMMIT. Do not replay or infer loss.
            raise RunRepositoryUnavailable("Run storage operation unconfirmed") from exc

    def bind_material_recovery(
        self, ownership: RunOwnership, *, context: "RunContext", agent: bool = True
    ) -> "PostgresMaterials":
        from .materials import PostgresMaterials

        return PostgresMaterials(ownership, context, agent, self)

    def bind_checkpoints(self, ownership: RunOwnership) -> "PostgresCheckpoints":
        from .checkpoints import PostgresCheckpoints

        return PostgresCheckpoints(self, ownership)

    def bind_agent_recovery(self, ownership: RunOwnership) -> "AgentSnapshots":
        from .recovery import AgentSnapshots

        return AgentSnapshots(self, ownership)

    async def _create(
        self,
        *,
        run_id: Identifier,
        workflow: WorkflowIdentity,
        effective_timeout_seconds: float | None,
        encoded: EncodedWorkflowInput | None,
    ) -> RunRecord:
        async with self._transaction() as cur:
            record = RunRecord(
                run_id=run_id,
                workflow=workflow,
                status=RunStatus.QUEUED,
                last_attempt=0,
                created_at=await self._store.authority_now(cur),
                started_at=None,
                ended_at=None,
                effective_timeout_seconds=effective_timeout_seconds,
                deadline_at=None,
                cancel_requested_at=None,
                failure=None,
            )
            await cur.execute(
                sql.SQL("""
                INSERT INTO {} (run_id, workflow_name, workflow_version, status,
                                created_at, effective_timeout_seconds)
                VALUES (%s, %s, %s, 'queued', %s, %s)
                ON CONFLICT (run_id) DO NOTHING
            """).format(self._runs),
                (
                    run_id,
                    workflow.name,
                    workflow.version,
                    record.created_at,
                    effective_timeout_seconds,
                ),
            )
            if cur.rowcount != 1:
                raise RunAlreadyExists(run_id)
            if encoded is not None:
                snapshot = WorkflowInputSnapshot.create(record, encoded)
                await cur.execute(
                    sql.SQL(
                        "INSERT INTO {} (run_id,snapshot) VALUES (%s,%s::json)"
                    ).format(sql.Identifier(self._store.schema, "workflow_inputs")),
                    (run_id, snapshot.model_dump_json()),
                )
                if cur.rowcount != 1:
                    raise RunRepositoryUnavailable("Workflow input not stored")
            return record

    async def load_workflow_input(
        self, ownership: RunOwnership
    ) -> WorkflowInputSnapshot | None:
        from .._runs import authorize

        async with self._transaction() as cur:
            state = await self._locked_state(cur, ownership.run_id)
            authorize(state, ownership, await self._store.authority_now(cur))
            await cur.execute(
                sql.SQL("SELECT snapshot::text FROM {} WHERE run_id=%s").format(
                    sql.Identifier(self._store.schema, "workflow_inputs")
                ),
                (ownership.run_id,),
            )
            row = await cur.fetchone()
            return (
                WorkflowInputSnapshot.read(row[0], run_id=ownership.run_id)
                if row
                else None
            )

    async def _read(
        self, cur: AsyncCursor, run_id: Identifier, *, lock: bool
    ) -> RunRecord:
        cur.row_factory = dict_row
        await cur.execute(
            sql.SQL("""
            SELECT run_id, workflow_name, workflow_version, status, last_attempt,
                   created_at, started_at, ended_at, effective_timeout_seconds, deadline_at,
                   cancel_requested_at, failure_code, failure_message
            FROM {} WHERE run_id = %s {}
        """).format(self._runs, sql.SQL("FOR UPDATE" if lock else "")),
            (run_id,),
        )
        row = await cur.fetchone()
        if row is None:
            raise RunNotFound(run_id)
        return _record(row)

    async def get(self, run_id: Identifier) -> RunRecord:
        async with self._transaction() as cur:
            return await self._read(cur, run_id, lock=False)

    async def list_attempts(self, run_id: Identifier) -> tuple[RunAttemptRecord, ...]:
        async with self._transaction() as cur:
            # One statement distinguishes a missing Run from an empty history.
            cur.row_factory = dict_row
            await cur.execute(
                sql.SQL("""
                SELECT a.run_id, a.attempt, a.started_at, a.worker_id,
                       a.ended_at, a.outcome, a.error_code
                FROM {} r LEFT JOIN {} a ON a.run_id = r.run_id
                WHERE r.run_id = %s ORDER BY a.attempt
            """).format(self._runs, self._attempts),
                (run_id,),
            )
            rows = await cur.fetchall()
            if not rows:
                raise RunNotFound(run_id)
            if rows[0]["attempt"] is None:
                return ()
            for row in rows:
                if row["outcome"] is not None:
                    row["outcome"] = RunAttemptOutcome(row["outcome"])
            return tuple(RunAttemptRecord(**row) for row in rows)

    async def _locked_state(self, cur: AsyncCursor, run_id: Identifier) -> _StoredRun:
        run = await self._read(cur, run_id, lock=True)
        # Closed history is immutable. Load at most the current open attempt.
        await cur.execute(
            sql.SQL("""
            SELECT attempt, started_at, worker_id, ownership_id, lease_until
            FROM {} WHERE run_id = %s AND ended_at IS NULL
        """).format(self._attempts),
            (run_id,),
        )
        row = await cur.fetchone()
        cur.row_factory = tuple_row
        if row is None:
            return _StoredRun(run)
        if run.status is not RunStatus.RUNNING or run.last_attempt != row["attempt"]:
            raise RunRepositoryUnavailable("Open attempt disagrees with Run")
        owner = RunOwnership(
            run_id=run_id,
            attempt=row["attempt"],
            ownership_id=row.pop("ownership_id"),
            lease_until=row.pop("lease_until"),
        )
        return _StoredRun(run, owner, (RunAttemptRecord(run_id=run_id, **row),))

    @asynccontextmanager
    async def _operation(self, run_id: Identifier) -> AsyncIterator[_Change]:
        async with self._transaction() as cur:
            before = await self._locked_state(cur, run_id)
            now = await self._store.authority_now(cur)
            run = before.record
            if now < (
                run.cancel_requested_at
                or run.ended_at
                or run.started_at
                or run.created_at
            ) or (before.attempts and now < before.attempts[-1].started_at):
                raise RunRepositoryUnavailable("Authority clock predates Run facts")
            change = _Change(before, now)
            yield change
            if change.state is not before:
                await self._publish(cur, before, change.state)

    async def _publish(
        self, cur: AsyncCursor, before: _StoredRun, after: _StoredRun
    ) -> None:
        run = after.record
        if run is not before.record:
            await cur.execute(
                sql.SQL("""
                UPDATE {} SET status=%s, last_attempt=%s, started_at=%s, ended_at=%s,
                    deadline_at=%s, cancel_requested_at=%s, failure_code=%s, failure_message=%s
                WHERE run_id=%s
            """).format(self._runs),
                (
                    run.status.value,
                    run.last_attempt,
                    run.started_at,
                    run.ended_at,
                    run.deadline_at,
                    run.cancel_requested_at,
                    run.failure.code if run.failure else None,
                    run.failure.message if run.failure else None,
                    run.run_id,
                ),
            )
            if cur.rowcount != 1:
                raise RunRepositoryUnavailable("Locked Run not updated")

        # During takeover close the old grant before inserting its successor.
        old, owner = before.ownership, after.ownership
        if old is not None and owner is not old:
            previous = after.attempts[0]
            await cur.execute(
                sql.SQL("""
                UPDATE {} SET ended_at=%s, outcome=%s, error_code=%s,
                              ownership_id=%s, lease_until=%s
                WHERE run_id=%s AND attempt=%s AND ownership_id=%s
            """).format(self._attempts),
                (
                    previous.ended_at,
                    previous.outcome.value if previous.outcome else None,
                    previous.error_code,
                    owner.ownership_id if previous.ended_at is None else None,
                    owner.lease_until if previous.ended_at is None else None,
                    run.run_id,
                    old.attempt,
                    old.ownership_id,
                ),
            )
            if cur.rowcount != 1:
                raise RunRepositoryUnavailable("Locked grant not updated")
        if owner is not None and owner.attempt > before.record.last_attempt:
            attempt = after.attempts[-1]
            await cur.execute(
                sql.SQL("""
                INSERT INTO {} (run_id, attempt, worker_id, started_at, ownership_id, lease_until)
                VALUES (%s, %s, %s, %s, %s, %s)
            """).format(self._attempts),
                (
                    run.run_id,
                    owner.attempt,
                    attempt.worker_id,
                    attempt.started_at,
                    owner.ownership_id,
                    owner.lease_until,
                ),
            )
            if cur.rowcount != 1:
                raise RunRepositoryUnavailable("New grant not stored")
