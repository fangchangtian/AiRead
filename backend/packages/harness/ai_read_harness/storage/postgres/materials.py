from contextlib import asynccontextmanager
from dataclasses import dataclass

from psycopg import sql

from ai_read_harness.contracts import canonical_json
from ai_read_harness.run.exceptions import RunRepositoryUnavailable

from .._materials import MaterialChange, MaterialOperations
from .._runs import authorize
from .runs import PostgresRunRepository


@dataclass(frozen=True, slots=True, repr=False)
class PostgresMaterials(MaterialOperations):
    _runs: PostgresRunRepository

    @asynccontextmanager
    async def _change(self, key):
        store = self._runs._store
        table = sql.Identifier(store.schema, "material_snapshots")
        async with self._runs._transaction() as cur:
            state = await self._runs._locked_state(cur, key.run_id)
            authorize(state, self._owner, await store.authority_now(cur))
            if self._agent:
                await cur.execute(
                    sql.SQL("SELECT snapshot::text FROM {} WHERE run_id=%s").format(
                        sql.Identifier(store.schema, "agent_recovery_snapshots")
                    ),
                    (key.run_id,),
                )
                row = await cur.fetchone()
                self._foundation(row[0] if row else None)
            await cur.execute(
                sql.SQL("""
                SELECT json_build_object('schema_version',schema_version,'key',json_build_object(
                    'run_id',run_id,'provider_name',provider_name,'model_step',model_step,
                    'provider_input_fingerprint',provider_input_fingerprint),
                    'mode',mode,'provider_version',provider_version,'payload',payload,
                    'content_digest',content_digest,'snapshot_digest',snapshot_digest)::text
                FROM {} WHERE run_id=%s AND provider_name=%s AND COALESCE(model_step,0)=%s
            """).format(table),
                (key.run_id, key.provider_name, key.model_step or 0),
            )
            row = await cur.fetchone()
            change = MaterialChange(row[0] if row else None)
            yield change
            now = await store.authority_now(cur)
            authorize(state, self._owner, now)
            saved = change.insert
            if saved is not None:
                await cur.execute(
                    sql.SQL("""
                   INSERT INTO {} (run_id,model_step,provider_name,provider_input_fingerprint,
                       mode,provider_version,schema_version,payload,content_digest,snapshot_digest,
                       created_by_attempt,created_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s::json,%s,%s,%s,%s)
                """).format(table),
                    (
                        key.run_id,
                        key.model_step,
                        key.provider_name,
                        key.provider_input_fingerprint,
                        saved.mode.value,
                        saved.provider_version,
                        saved.schema_version,
                        canonical_json(saved.payload),
                        saved.content_digest,
                        saved.snapshot_digest,
                        self._owner.attempt,
                        now,
                    ),
                )
                if cur.rowcount != 1:
                    raise RunRepositoryUnavailable("Material not saved")
