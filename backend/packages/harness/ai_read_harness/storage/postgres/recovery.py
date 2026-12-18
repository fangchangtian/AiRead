from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from psycopg import sql

from ai_read_harness.checkpoints import CheckpointKey, CheckpointScope
from ai_read_harness.run.exceptions import RunRepositoryUnavailable
from ai_read_harness.run.ownership import RunOwnership

from .._recovery import AgentSnapshotOperations, SnapshotChange
from .._runs import authorize
from .runs import PostgresRunRepository


@dataclass(frozen=True, slots=True, repr=False)
class AgentSnapshots(AgentSnapshotOperations):
    _runs: PostgresRunRepository
    _owner: RunOwnership

    @asynccontextmanager
    async def _change(self) -> AsyncIterator[SnapshotChange]:
        key = self._owner.run_id
        store = self._runs._store
        table = sql.Identifier(store.schema, "agent_recovery_snapshots")
        async with self._runs._transaction() as cur:
            state = await self._runs._locked_state(cur, key)
            now = await store.authority_now(cur)
            authorize(state, self._owner, now)
            await cur.execute(
                sql.SQL("SELECT snapshot::text FROM {} WHERE run_id=%s").format(table),
                (key,),
            )
            row = await cur.fetchone()
            change = SnapshotChange(now, row[0] if row else None)
            yield change
            if change.digests is None:
                return
            entries = sql.Identifier(store.schema, "agent_entries")
            await cur.execute(
                sql.SQL("SELECT evidence::text FROM {} WHERE run_id=%s").format(
                    entries
                ),
                (key,),
            )
            entry = await cur.fetchone()
            evidence = entry[0] if entry else None
            head = None
            conflicts = False
            if evidence is not None or change.position is not None:
                workflow = CheckpointKey(run_id=key, scope=CheckpointScope.WORKFLOW)
                head = (
                    await self._runs.bind_checkpoints(self._owner)._read(
                        cur, workflow, None, state=state, writing=False
                    )
                ).head
                await cur.execute(
                    sql.SQL("""
                    SELECT EXISTS (SELECT 1 FROM {} WHERE run_id=%s AND scope='agent')
                        OR EXISTS (SELECT 1 FROM {} WHERE run_id=%s AND scope='agent')
                        OR EXISTS (SELECT 1 FROM {} WHERE run_id=%s)
                        OR EXISTS (SELECT 1 FROM {} WHERE run_id=%s)
                """).format(
                        *(
                            sql.Identifier(store.schema, name)
                            for name in (
                                "checkpoint_heads",
                                "checkpoint_commits",
                                "tool_executions",
                                "material_snapshots",
                            )
                        )
                    ),
                    (key,) * 4,
                )
                conflicts = (await cur.fetchone())[0]
            updated = change.resolve_entry(
                self._owner,
                recorded=entry is not None,
                evidence=evidence,
                head=head,
                conflicts=conflicts,
            )
            authorize(state, self._owner, await store.authority_now(cur))
            if entry is None:
                await cur.execute(
                    sql.SQL(
                        "INSERT INTO {} (run_id,evidence) VALUES (%s,%s::json)"
                    ).format(entries),
                    (key, updated),
                )
            elif updated is None:
                await cur.execute(
                    sql.SQL(
                        "UPDATE {} SET evidence=NULL WHERE run_id=%s AND evidence IS NOT NULL"
                    ).format(entries),
                    (key,),
                )
            else:
                return  # identical declaration
            if cur.rowcount != 1:
                raise RunRepositoryUnavailable("Agent entry not confirmed")
            if change.insert is not None:
                authorize(state, self._owner, await store.authority_now(cur))
                await cur.execute(
                    sql.SQL(
                        "INSERT INTO {} (run_id,snapshot) VALUES (%s,%s::json)"
                    ).format(table),
                    (key, change.insert),
                )
                if cur.rowcount != 1:
                    raise RunRepositoryUnavailable("Agent recovery snapshot not stored")
