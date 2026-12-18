"""Checkpoint heads and compact receipts share the parent Run transaction."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import UUID

from psycopg import AsyncCursor, sql
from psycopg.rows import dict_row, tuple_row

from ai_read_harness.checkpoints import (
    CheckpointCommitRecord,
    CheckpointConflict,
    CheckpointKey,
    CheckpointPayload,
    CheckpointRef,
    CheckpointScope,
    CheckpointSnapshot,
    InvalidCheckpoint,
)
from ai_read_harness.run.exceptions import RunRepositoryUnavailable
from ai_read_harness.run.ownership import RunOwnership

from .._checkpoints import CheckpointChange, CheckpointOperations
from .._runs import _StoredRun, authorize
from .runs import PostgresRunRepository


@dataclass(frozen=True, slots=True, repr=False)
class PostgresCheckpoints(CheckpointOperations):
    _runs: PostgresRunRepository
    _owner: RunOwnership

    def _table(self, name: str) -> sql.Identifier:
        return sql.Identifier(self._runs._store.schema, name)

    async def _read(
        self,
        cur: AsyncCursor,
        key: CheckpointKey,
        commit_id: UUID | None,
        *,
        state: _StoredRun,
        writing: bool,
    ) -> CheckpointChange:
        pair = (key.run_id, key.scope.value)
        store = self._runs._store
        locked_at = await store.authority_now(cur)
        authorize(state, self._owner, locked_at)
        cur.row_factory = dict_row
        await cur.execute(
            sql.SQL("""
          SELECT revision,commit_id,attempt,committed_at,payload_format,payload_version,payload,content_digest
          FROM {} WHERE run_id=%s AND scope=%s
        """).format(self._table("checkpoint_heads")),
            pair,
        )
        row = await cur.fetchone()
        # Select the actual latest commit independently, to detect a missing or
        # stale head even when an older head still has a valid checksum.
        query = sql.SQL("""
          SELECT revision,commit_id,attempt,committed_at,expected_revision,request_digest
          FROM {} WHERE run_id=%s AND scope=%s
        """).format(self._table("checkpoint_commits"))
        await cur.execute(query + sql.SQL(" ORDER BY revision DESC LIMIT 1"), pair)
        last = await cur.fetchone()
        found = None
        if commit_id is not None:
            if last and last["commit_id"] == commit_id:
                found = last.copy()
            else:
                await cur.execute(
                    query + sql.SQL(" AND commit_id=%s"), (*pair, commit_id)
                )
                found = await cur.fetchone()
        cur.row_factory = tuple_row

        def receipt(fields):
            if fields is None:
                return None
            return CheckpointCommitRecord(
                ref=CheckpointRef(key=key, revision=fields.pop("revision")), **fields
            )

        try:
            head = None
            if row:
                payload = CheckpointPayload(
                    format=row.pop("payload_format"),
                    version=row.pop("payload_version"),
                    data=row.pop("payload"),
                )
                head = CheckpointSnapshot(
                    ref=CheckpointRef(key=key, revision=row.pop("revision")),
                    payload=payload,
                    **row,
                )
            latest, requested = receipt(last), receipt(found)
        except (TypeError, ValueError) as exc:
            raise InvalidCheckpoint("Invalid persisted checkpoint") from exc
        foundation = None
        if head or writing:
            table = (
                "workflow_inputs"
                if key.scope is CheckpointScope.WORKFLOW
                else "agent_recovery_snapshots"
            )
            await cur.execute(
                sql.SQL("SELECT snapshot::text FROM {} WHERE run_id=%s").format(
                    self._table(table)
                ),
                (key.run_id,),
            )
            snapshot = await cur.fetchone()
            if snapshot:
                foundation = snapshot[0]
        change = CheckpointChange(locked_at, head, latest, requested)
        change.check(key, commit_id, state.record, foundation, writing=writing)
        change.now = await store.authority_now(cur)
        authorize(state, self._owner, change.now)
        return change

    @asynccontextmanager
    async def _change(
        self, key: CheckpointKey, commit_id: UUID | None, *, writing: bool = False
    ) -> AsyncIterator[CheckpointChange]:
        async with self._runs._transaction() as cur:
            state = await self._runs._locked_state(cur, key.run_id)
            change = await self._read(cur, key, commit_id, state=state, writing=writing)
            yield change
            if change.pending is None:
                return
            record, head = change.pending
            # Recheck after hashing potentially large payloads. We still hold the Run lock.
            authorize(state, self._owner, await self._runs._store.authority_now(cur))
            metadata = (
                key.run_id,
                key.scope.value,
                record.commit_id,
                record.ref.revision,
                record.attempt,
                record.committed_at,
            )
            await cur.execute(
                sql.SQL("""
                INSERT INTO {} (run_id,scope,commit_id,revision,attempt,committed_at,expected_revision,request_digest)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            """).format(self._table("checkpoint_commits")),
                (*metadata, record.expected_revision, record.request_digest),
            )
            if cur.rowcount != 1:
                raise RunRepositoryUnavailable("Checkpoint receipt not saved")
            await cur.execute(
                sql.SQL("""
                INSERT INTO {} AS h (run_id,scope,commit_id,revision,attempt,committed_at,
                    payload_format,payload_version,payload,content_digest)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (run_id,scope) DO UPDATE SET
                    commit_id=EXCLUDED.commit_id, revision=EXCLUDED.revision,
                    attempt=EXCLUDED.attempt, committed_at=EXCLUDED.committed_at,
                    payload_format=EXCLUDED.payload_format, payload_version=EXCLUDED.payload_version,
                    payload=EXCLUDED.payload, content_digest=EXCLUDED.content_digest
                WHERE h.revision=%s
            """).format(self._table("checkpoint_heads")),
                (
                    *metadata,
                    head.payload.format,
                    head.payload.version,
                    head.payload.data,
                    head.content_digest,
                    record.expected_revision,
                ),
            )
            if cur.rowcount != 1:
                raise CheckpointConflict("Checkpoint head changed")
