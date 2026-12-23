"""Append only local turns. Inheritance is evaluated in one database snapshot."""

from hashlib import sha256
import json
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from app.reading.models import (
    Question,
    ReadingSession,
    ReadingTurn,
    ReadingMissing,
    InvalidReading,
    SessionConflict,
    ReadingProgress,
)
from app.shared.ids import new_ulid

_FIELDS = (
    "session_id, book_id, parent_session_id, fork_turn_id, created_at, title, archived"
)
# A nested fork may cut inside inherited history. Carry the earliest applicable
# bound through every parent; a null cut on a child means before the first turn.
_HISTORY = """
WITH RECURSIVE lineage AS (
    SELECT session_id,parent_session_id,fork_turn_id,NULL::bigint AS ceiling
    FROM ai_read_app.reading_sessions WHERE user_id=%s AND session_id=%s
    UNION ALL
    SELECT p.session_id,p.parent_session_id,p.fork_turn_id,
           least(l.ceiling,coalesce(cut.ordinal,0))
    FROM lineage l
    JOIN ai_read_app.reading_sessions p ON p.session_id=l.parent_session_id
    LEFT JOIN ai_read_app.reading_turns cut ON cut.turn_id=l.fork_turn_id
    WHERE p.user_id=%s AND (l.ceiling IS NULL OR l.ceiling>0)
)
SELECT t.session_id,t.version_id,t.turn_id,t.task_id,t.question,t.answer,
       job.input->>'web_query' AS web_query, job.result->'web_sources' AS web_sources,
       job.result->'web_queries' AS web_queries,
       job.result->'web_used' AS web_used,t.citations,t.citation_warnings,
       t.position,t.selection,t.reading_scope,t.delivered_at,t.note_ids,t.note_revisions
FROM lineage l JOIN ai_read_app.reading_turns t USING(session_id)
LEFT JOIN ai_read_app.tasks job ON job.task_id=t.task_id AND job.user_id=t.user_id
WHERE t.user_id=%s AND (l.ceiling IS NULL OR t.ordinal<=l.ceiling)
ORDER BY t.ordinal
"""


class PostgresSessions:
    def __init__(self, pool: AsyncConnectionPool):
        self.pool = pool

    async def create(self, user, key, book_id, parent, cut, command):
        digest = sha256(json.dumps(command, sort_keys=True).encode()).hexdigest()
        async with (
            self.pool.connection() as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                f"""INSERT INTO ai_read_app.reading_sessions
                (session_id,user_id,book_id,parent_session_id,fork_turn_id,request_key,command_digest)
                VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(user_id,request_key) DO NOTHING
                RETURNING {_FIELDS}""",
                (new_ulid(), user, book_id, parent, cut, key, digest),
            )
            row = await cur.fetchone()
            if row is None:
                await cur.execute(
                    f"""SELECT {_FIELDS} FROM ai_read_app.reading_sessions
                     WHERE user_id=%s AND request_key=%s AND command_digest=%s""",
                    (user, key, digest),
                )
                row = await cur.fetchone()
                if not row:
                    raise SessionConflict()
            return ReadingSession(**row)

    async def get(self, user, session_id):
        async with (
            self.pool.connection() as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                f"SELECT {_FIELDS} FROM ai_read_app.reading_sessions WHERE user_id=%s AND session_id=%s",
                (user, session_id),
            )
            row = await cur.fetchone()
            if not row:
                raise ReadingMissing()
            return ReadingSession(**row)

    async def list_sessions(self, user, book_id):
        async with (
            self.pool.connection() as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                f"""SELECT {_FIELDS} FROM ai_read_app.reading_sessions
                WHERE user_id=%s AND book_id=%s ORDER BY created_at DESC,session_id""",
                (user, book_id),
            )
            return [ReadingSession(**row) for row in await cur.fetchall()]

    async def edit(self, user, session_id, edit):
        async with (
            self.pool.connection() as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                f"""UPDATE ai_read_app.reading_sessions
            SET title=coalesce(%s,title), archived=coalesce(%s,archived)
            WHERE user_id=%s AND session_id=%s RETURNING {_FIELDS}""",
                (edit.title, edit.archived, user, session_id),
            )
            if not (row := await cur.fetchone()):
                raise ReadingMissing()
            return ReadingSession(**row)

    async def marks(self, user, book, version):
        async with (
            self.pool.connection() as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                """SELECT id,start_pos as start,end_pos as "end",comment FROM ai_read_app.highlights
            WHERE user_id=%s AND book_id=%s AND version_id=%s ORDER BY start_pos,id""",
                (user, book, version),
            )
            return await cur.fetchall()

    async def highlight(self, user, mark):
        a = mark.anchor
        key = new_ulid()
        async with self.pool.connection() as conn:
            await conn.execute(
                """INSERT INTO ai_read_app.highlights(id,user_id,book_id,version_id,start_pos,end_pos,comment)
            VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                (key, user, a.book_id, a.version_id, a.start, a.end, mark.comment),
            )
        return key

    async def remove_mark(self, user, key):
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "DELETE FROM ai_read_app.highlights WHERE user_id=%s AND id=%s",
                (user, key),
            )
            if not cur.rowcount:
                raise ReadingMissing()

    async def queue(self, user, session_id):
        await self.get(user, session_id)
        async with (
            self.pool.connection() as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                """SELECT task_id, input->>'question' AS question FROM ai_read_app.tasks
            WHERE user_id=%s AND ordering_key=%s AND task_type='reading.ask'
            AND delivery_status IN ('pending','blocked')
            AND error_code IS DISTINCT FROM 'TASK_ANSWER_REJECTED' ORDER BY queue_position""",
                (user, "reading:" + session_id),
            )
            return await cur.fetchall()

    async def history(self, user, session_id):
        await self.get(user, session_id)
        async with (
            self.pool.connection() as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(_HISTORY, (user, session_id, user, user))
            return [ReadingTurn(**row) for row in await cur.fetchall()]

    async def progress(self, user, book_id):
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """SELECT version_id,offset_chars,updated_at FROM ai_read_app.reading_progress
                WHERE user_id=%s AND book_id=%s""",
                (user, book_id),
            )
            row = await cur.fetchone()
            if row:
                version, pos, stamp = row
                return ReadingProgress(
                    position=dict(
                        book_id=book_id, version_id=version, start=pos, end=pos
                    ),
                    updated_at=stamp,
                )
            return None

    async def save_progress(self, user, anchor):
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """INSERT INTO ai_read_app.reading_progress
                (user_id,book_id,version_id,offset_chars) VALUES (%s,%s,%s,%s)
                ON CONFLICT(user_id,book_id) DO UPDATE SET version_id=excluded.version_id,
                  offset_chars=excluded.offset_chars,updated_at=clock_timestamp()
                RETURNING updated_at""",
                (user, anchor.book_id, anchor.version_id, anchor.start),
            )
            return ReadingProgress(
                position=anchor, updated_at=(await cur.fetchone())[0]
            )


async def publish_turn(conn, task):
    question = Question.model_validate(task.input)
    result = task.result
    await conn.execute(
        """UPDATE ai_read_app.reading_sessions SET title=left(%s,32)
        WHERE session_id=%s AND user_id=%s AND title=''""",
        (question.question, question.session_id, task.user_id),
    )
    if (
        result["session_id"] != question.session_id
        or task.ordering_key != "reading:" + question.session_id
    ):
        raise ValueError("Turn session mismatch")
    revisions = {}
    if question.note_ids:
        from .notes import active

        book = await conn.execute(
            "SELECT book_id FROM ai_read_app.reading_sessions WHERE session_id=%s AND user_id=%s",
            (question.session_id, task.user_id),
        )
        session = await book.fetchone()
        if not session:
            raise ReadingMissing()
        await active(conn, task.user_id, session[0], question.note_ids)
        frozen = await conn.execute(
            "SELECT snapshots FROM ai_read_app.task_notes WHERE task_id=%s FOR SHARE",
            (task.task_id,),
        )
        row = await frozen.fetchone()
        intent = task.submission()
        if not row or not intent or row[0] != intent.encoded.payload.get("notes"):
            raise InvalidReading()
        revisions = {n["note_id"]: n["revision"] for n in row[0]}
        if list(revisions) != question.note_ids:
            raise ReadingMissing()
    cur = await conn.execute(
        """INSERT INTO ai_read_app.reading_turns
        (turn_id,task_id,user_id,book_id,session_id,version_id,question,position,selection,reading_scope,answer,citations,citation_warnings,delivered_at,note_ids,note_revisions)
        SELECT %s,%s,s.user_id,s.book_id,s.session_id,v.version_id,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s
        FROM ai_read_app.reading_sessions s JOIN ai_read_app.book_versions v USING(book_id)
        WHERE s.user_id=%s AND s.session_id=%s AND v.version_id=%s AND v.published""",
        (
            result["turn_id"],
            task.task_id,
            question.question,
            Jsonb(question.position.model_dump()) if question.position else None,
            Jsonb(question.selection.model_dump()) if question.selection else None,
            question.reading_scope,
            result["answer"],
            Jsonb(result["citations"]),
            Jsonb(result["citation_warnings"]),
            task.delivered_at,
            Jsonb(question.note_ids),
            Jsonb(revisions),
            task.user_id,
            question.session_id,
            question.version_id,
        ),
    )
    if cur.rowcount != 1:
        raise ReadingMissing()
