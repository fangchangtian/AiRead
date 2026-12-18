from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, Text, Uuid, func, select, update
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.database.models import Base
from app.modules.books.models import Book
from app.modules.books.repository import BookRepository
from app.modules.reading.repository import ReadingSession
from app.modules.reading.retrieval import IndexVersion


class ReadingMemoryRecord(Base):
    __tablename__ = "reading_memory"

    session_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey(ReadingSession.id, ondelete="CASCADE"), primary_key=True)
    book_id: Mapped[str] = mapped_column(Text)
    index_updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    index_job_id: Mapped[str | None] = mapped_column(Text)
    revision: Mapped[UUID] = mapped_column(Uuid)
    covered_turn_count: Mapped[int]
    covered_through_turn_id: Mapped[UUID] = mapped_column(Uuid)
    prefix_digest: Mapped[str] = mapped_column(Text)
    schema_version: Mapped[int]
    policy_version: Mapped[str] = mapped_column(Text)
    summary: Mapped[dict] = mapped_column(JSONB)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PostgresReadingMemoryRepository:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], user_id: str, session_id: UUID) -> None:
        self._sessions = sessions
        self._user_id = user_id
        self._session_id = session_id

    def _owned_session(self, book_id: str):
        return select(ReadingSession.id).where(
            ReadingSession.id == self._session_id,
            ReadingSession.user_id == self._user_id,
            ReadingSession.book_id == book_id,
        )

    async def read(self, book_id: str, index_version: IndexVersion) -> ReadingMemoryRecord | None:
        async with self._sessions() as db:
            if await BookRepository(db).get_ready_index_version(book_id, self._user_id) != index_version:
                return None
            return await db.scalar(select(ReadingMemoryRecord).where(
                ReadingMemoryRecord.session_id == self._session_id,
                ReadingMemoryRecord.book_id == book_id,
                self._owned_session(book_id).exists(),
            ))

    async def replace(self, record: ReadingMemoryRecord, *, expected_revision: UUID | None) -> bool:
        async with self._sessions() as db, db.begin():
            # Hold the book and session stable from version validation through the write.
            book = await db.scalar(select(Book.id).where(
                Book.id == record.book_id, Book.user_id == self._user_id,
            ).with_for_update(read=True))
            if book is None or await db.scalar(self._owned_session(record.book_id).with_for_update(read=True)) is None:
                return False
            version = await BookRepository(db).get_ready_index_version(book, self._user_id)
            if version != (record.index_updated_at, record.index_job_id):
                return False

            values = {
                column.key: getattr(record, column.key)
                for column in ReadingMemoryRecord.__table__.columns if column.key not in {"session_id", "updated_at"}
            }
            if expected_revision is None:
                statement = insert(ReadingMemoryRecord).values(session_id=self._session_id, **values)
                write = statement.on_conflict_do_nothing(index_elements=["session_id"])
            else:
                write = update(ReadingMemoryRecord).where(
                    ReadingMemoryRecord.session_id == self._session_id,
                    ReadingMemoryRecord.revision == expected_revision,
                ).values(**values, updated_at=func.now())
            return await db.scalar(write.returning(ReadingMemoryRecord.revision)) is not None
