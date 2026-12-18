"""Run with python -m app.modules.notes.worker after migration 013."""

import asyncio
import sys
from contextlib import closing

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from pymilvus import MilvusException
from app.core.logging import get_logger

from app.infra.database.session import AsyncSessionFactory, close_database
from app.infra.vector import notes

logger = get_logger(__name__)


async def process(client, sessions=AsyncSessionFactory):
    async with sessions.begin() as db:
        old = await db.scalar(
            text("""
            SELECT revision FROM reading_note_cleanup LIMIT 1 FOR UPDATE SKIP LOCKED
        """)
        )
        if old:
            await asyncio.to_thread(
                client.delete, notes.COLLECTION, filter=f'revision == "{old}"', timeout=15
            )
            await db.execute(text("DELETE FROM reading_note_cleanup WHERE revision=:old"), {"old": old})
        row = (
            await db.execute(
                text("""
            SELECT id,user_id,book_id,revision FROM reading_notes
            WHERE state <> 'ready' AND retry_at <= now()
            ORDER BY retry_at LIMIT 1 FOR UPDATE SKIP LOCKED
        """)
            )
        ).first()
        if row is None:
            return bool(old)
        units = (
            (
                await db.execute(
                    text("""
            SELECT id,question,answer FROM reading_note_units WHERE note_id=:id
        """),
                    {"id": row.id},
                )
            )
            .mappings()
            .all()
        )
        failure = None
        try:
            await notes.write(client, row, units)
        except Exception as exc:
            failure = type(exc).__name__
        await db.execute(
            text("""
            UPDATE reading_notes SET state=:state, attempts=attempts+1, failure=:failure,
                retry_at=now()+interval '5 seconds' * power(2,least(attempts,7))
            WHERE id=:id AND revision=:revision
        """),
            dict(id=row.id, revision=row.revision, failure=failure, state="failed" if failure else "ready"),
        )
        return True


async def main():
    try:
        while True:
            try:
                with closing(notes.connect()) as client:
                    notes.initialize(client)
                    while True:
                        if not await process(client):
                            await asyncio.sleep(2)
            except (MilvusException, SQLAlchemyError, OSError) as error:
                logger.warning("notes_worker_retry", error_type=type(error).__name__)
                await asyncio.sleep(10)
    finally:
        await close_database()


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main())
