import json
from uuid import uuid4

from sqlalchemy import text

from app.core.exceptions import ApplicationError
from app.infra.database.session import AsyncSessionFactory
from app.modules.notes.units import plan_sections, units_for


class MissingNote(ApplicationError):
    status_code = 404
    code = "NOTE_NOT_FOUND"
    message = "笔记不存在或已删除"


class Notes:
    def __init__(self, user, book, sessions=AsyncSessionFactory):
        self.scope = dict(user_id=user, book_id=book)
        self.sessions = sessions

    async def save(self, session_id, turn, chat=None):
        async with self.sessions() as db:
            existing = await db.scalar(
                text("""SELECT id FROM reading_notes WHERE user_id=:user_id AND book_id=:book_id
                        AND session_id=:session AND turn_id=:turn"""),
                dict(self.scope, session=session_id, turn=turn.turn_id),
            )
        if existing:
            return existing
        key = uuid4()
        sections = await plan_sections(turn, chat)
        async with self.sessions.begin() as db:
            row = (
                await db.execute(
                    text("""
                INSERT INTO reading_notes(id,user_id,book_id,session_id,turn_id,snapshot,revision)
                VALUES (:id,:user_id,:book_id,:session,:turn,CAST(:snapshot AS jsonb),:revision)
                ON CONFLICT(user_id,book_id,session_id,turn_id)
                DO UPDATE SET session_id=excluded.session_id RETURNING id
            """),
                    dict(
                        self.scope,
                        id=key,
                        session=session_id,
                        turn=turn.turn_id,
                        snapshot=turn.model_dump_json(),
                        revision=uuid4(),
                    ),
                )
            ).scalar_one()
            if row == key:
                await db.execute(
                    text("""
                    INSERT INTO reading_note_units
                    (id,note_id,position,question,answer,start_offset,end_offset,citations,inferred)
                    VALUES (:id,:note_id,:position,:question,:answer,:start_offset,:end_offset,:citations,:inferred)
                """),
                    units_for(key, turn, sections),
                )
            return row

    async def read(self):
        async with self.sessions() as db:
            return (
                await db.execute(
                    text("""
                SELECT n.*, (SELECT jsonb_agg(to_jsonb(u) ORDER BY position)
                    FROM reading_note_units u WHERE u.note_id=n.id) AS units
                FROM reading_notes n WHERE user_id=:user_id AND book_id=:book_id
                ORDER BY created_at,id
            """),
                    self.scope,
                )
            ).all()

    async def change(self, key, comment=None):
        command = (
            "DELETE FROM reading_notes" if comment is None else "UPDATE reading_notes SET comment=:comment"
        )
        async with self.sessions.begin() as db:
            result = await db.execute(
                text(
                    command
                    + """
                WHERE id=:id AND user_id=:user_id AND book_id=:book_id RETURNING id
            """
                ),
                dict(self.scope, id=key, comment=comment),
            )
            if result.scalar_one_or_none() is None:
                raise MissingNote()
            await db.execute(
                text("""
                DELETE FROM reading_note_drafts WHERE user_id=:user_id AND book_id=:book_id
                AND jsonb_path_exists(chapters, '$[*].items[*] ? (@.note_id == $key)',
                    jsonb_build_object('key',CAST(:key AS text)))
            """),
                dict(self.scope, key=str(key)),
            )

    async def rebuild(self):
        async with self.sessions.begin() as db:
            await db.execute(
                text("""
                UPDATE reading_notes SET revision=gen_random_uuid(), state='pending',
                    attempts=0,retry_at=now(),failure=NULL WHERE user_id=:user_id AND book_id=:book_id
            """),
                self.scope,
            )

    async def draft(self, chapters=None, expected=None):
        async with self.sessions.begin() as db:
            if chapters is not None:
                rows = await db.execute(
                    text("""
                    SELECT id,comment FROM reading_notes WHERE user_id=:user_id AND book_id=:book_id
                    ORDER BY id FOR SHARE
                """),
                    self.scope,
                )
                current = {row.id: row.comment for row in rows}
                if any(current.get(key) != value for key, value in expected.items()):
                    raise MissingNote("笔记已变更，请刷新后重新生成")
                await db.execute(
                    text("""
                    INSERT INTO reading_note_drafts VALUES(:user_id,:book_id,CAST(:chapters AS jsonb))
                    ON CONFLICT(user_id,book_id) DO UPDATE SET chapters=excluded.chapters
                """),
                    dict(self.scope, chapters=json.dumps(chapters, ensure_ascii=False)),
                )
            return (
                await db.execute(
                    text("""
                SELECT chapters FROM reading_note_drafts WHERE user_id=:user_id AND book_id=:book_id
            """),
                    self.scope,
                )
            ).scalar_one_or_none() or []
