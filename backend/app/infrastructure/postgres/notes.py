"""Scope every lookup by owner and book. Snapshots survive source removal."""

import json
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from app.notes.projection import project
from app.notes.models import Conflict, Missing, Invalid
from app.shared.ids import new_ulid

_FIELDS = "id,revision,content,created_at,updated_at,deleted"


class PostgresNotes:
    def __init__(self, pool):
        self.pool = pool

    async def list(self, user, book, kind, deleted=False, after=None, before=None):
        async with (
            self.pool.connection() as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                f"""SELECT {_FIELDS} FROM ai_read_app.notebooks
                WHERE user_id=%s AND book_id=%s AND kind=%s AND deleted=%s
                AND created_at>=coalesce(%s::timestamptz,'-infinity')
                AND created_at<coalesce(%s::timestamptz,'infinity')
                ORDER BY created_at DESC,id""",
                (user, book, kind, deleted, after, before),
            )
            return await cur.fetchall()

    async def get(self, user, book, kind, key):
        async with (
            self.pool.connection() as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                f"SELECT {_FIELDS} FROM ai_read_app.notebooks WHERE user_id=%s AND book_id=%s AND kind=%s AND id=%s",
                (user, book, kind, key),
            )
            if row := await cur.fetchone():
                return row
            raise Missing()

    async def save(
        self, user, book, kind, content, *, source=None, key=None, revision=None
    ):
        encoded = json.dumps(content, ensure_ascii=False)
        if len(encoded) > 2000000 or "\\u0000" in encoded:
            raise Invalid()
        async with (
            self.pool.connection() as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            if key is None:
                await cur.execute(
                    f"""INSERT INTO ai_read_app.notebooks AS n(id,user_id,book_id,kind,content,source_key)
                    VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT (user_id,book_id,kind,source_key)
                    DO UPDATE SET source_key=n.source_key WHERE NOT n.deleted RETURNING {_FIELDS}""",
                    (new_ulid(), user, book, kind, Jsonb(content), source),
                )
            else:
                await cur.execute(
                    f"""UPDATE ai_read_app.notebooks SET content=%s,revision=revision+1,updated_at=now()
                    WHERE user_id=%s AND book_id=%s AND kind=%s AND id=%s AND revision=%s AND NOT deleted
                    RETURNING {_FIELDS}""",
                    (Jsonb(content), user, book, kind, key, revision),
                )
            if row := await cur.fetchone():
                return row
            raise Conflict()

    async def toggle(self, user, book, kind, key, revision, deleted):
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """UPDATE ai_read_app.notebooks SET deleted=%s,revision=revision+1,updated_at=now()
                WHERE user_id=%s AND book_id=%s AND kind=%s AND id=%s AND revision=%s AND deleted<>%s RETURNING revision""",
                (deleted, user, book, kind, key, revision, deleted),
            )
            if row := await cur.fetchone():
                return row[0]
            raise Conflict()

    async def frozen(self, user, book, task_id, ids):
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """SELECT snapshots FROM ai_read_app.task_notes JOIN ai_read_app.tasks USING(task_id)
                WHERE task_id=%s AND user_id=%s""",
                (task_id, user),
            )
            row = await cur.fetchone()
            if not row or any(not isinstance(item, dict) for item in row[0]):
                raise Missing()
            if [item.get("note_id") for item in row[0]] != ids:
                raise Missing()
            await active(conn, user, book, ids)
            return row[0]

    async def check(self, user, book, ids):
        async with self.pool.connection() as conn:
            await active(conn, user, book, ids)


async def active(conn, user, book, ids):
    cur = await conn.execute(
        """SELECT id,revision,content FROM ai_read_app.notebooks
        WHERE user_id=%s AND book_id=%s AND kind='note' AND NOT deleted AND id=ANY(%s)
        ORDER BY id FOR SHARE""",
        (user, book, ids),
    )
    rows = {key: (rev, c) for key, rev, c in await cur.fetchall()}
    if len(rows) != len(ids):
        raise Missing()
    return rows


async def freeze(conn, task):
    ids = task.input.get("note_ids", [])
    if not ids:
        return
    cur = await conn.execute(
        "SELECT book_id FROM ai_read_app.reading_sessions WHERE user_id=%s AND session_id=%s",
        (task.user_id, task.input["session_id"]),
    )
    row = await cur.fetchone()
    if not row:
        raise Missing()
    rows = await active(conn, task.user_id, row[0], ids)
    snapshots = []
    for key in ids:
        revision, c = rows[key]
        text = project(c, task.input)
        snapshots.append(dict(note_id=key, revision=revision, text=text))
    await conn.execute(
        "INSERT INTO ai_read_app.task_notes(task_id,snapshots) VALUES(%s,%s)",
        (task.task_id, Jsonb(snapshots)),
    )
