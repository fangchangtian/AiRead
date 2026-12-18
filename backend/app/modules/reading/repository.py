from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Text, Uuid, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.database.models import Base
from app.modules.books.models import Book


class ReadingSession(Base):
    __tablename__ = "reading_sessions"
    __table_args__ = (
        Index("ix_reading_sessions_user_book", "user_id", "book_id"),
        Index("ix_reading_sessions_book", "book_id"),
        Index("ux_reading_sessions_fork_request", "parent_session_id", "fork_request_key", unique=True),
        Index("ix_reading_sessions_fork_source", "fork_source_session_id"),
        CheckConstraint(
            "num_nonnulls(parent_session_id, fork_source_session_id, fork_turn_id, fork_checkpoint_id, fork_request_key) "
            "IN (0, 5) AND parent_session_id IS DISTINCT FROM id AND fork_source_session_id IS DISTINCT FROM id",
            name="ck_reading_sessions_fork",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64))
    book_id: Mapped[str] = mapped_column(Text, ForeignKey(Book.id, ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    title: Mapped[str | None] = mapped_column(String(100))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    parent_session_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("reading_sessions.id", deferrable=True, initially="DEFERRED"),
    )
    fork_source_session_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("reading_sessions.id", deferrable=True, initially="DEFERRED"),
    )
    fork_turn_id: Mapped[UUID | None] = mapped_column(Uuid)
    fork_checkpoint_id: Mapped[str | None] = mapped_column(Text)
    fork_request_key: Mapped[str | None] = mapped_column(String(128))


class ReadingSessionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, session_id: UUID, user_id: str, book_id: str) -> ReadingSession:
        reading = ReadingSession(id=session_id, user_id=user_id, book_id=book_id)
        self._session.add(reading)
        await self._session.flush()
        return reading

    async def get_owned(self, session_id: UUID, user_id: str) -> ReadingSession | None:
        return await self._session.scalar(select(ReadingSession).where(
            ReadingSession.id == session_id, ReadingSession.user_id == user_id,
        ))

    async def get_branch_request(self, parent: ReadingSession, key: str) -> ReadingSession | None:
        return await self._session.scalar(select(ReadingSession).where(
            ReadingSession.parent_session_id == parent.id, ReadingSession.fork_request_key == key,
            ReadingSession.user_id == parent.user_id, ReadingSession.book_id == parent.book_id,
        ))

    async def add_branch(
        self, session_id: UUID, parent: ReadingSession, source_session_id: UUID,
        turn_id: UUID, checkpoint_id: str, key: str,
    ) -> ReadingSession | None:
        statement = insert(ReadingSession).values(
            id=session_id, user_id=parent.user_id, book_id=parent.book_id,
            parent_session_id=parent.id, fork_source_session_id=source_session_id,
            fork_turn_id=turn_id, fork_checkpoint_id=checkpoint_id, fork_request_key=key,
        ).on_conflict_do_nothing(index_elements=["parent_session_id", "fork_request_key"])
        return await self._session.scalar(statement.returning(ReadingSession))

    async def list_owned(
        self, user_id: str, book_id: str, *, offset: int, limit: int, archived: bool = False,
    ) -> list[ReadingSession]:
        archive_filter = ReadingSession.archived_at.is_not(None) if archived else ReadingSession.archived_at.is_(None)
        statement = (
            select(ReadingSession)
            .where(ReadingSession.user_id == user_id, ReadingSession.book_id == book_id, archive_filter)
            .order_by(ReadingSession.created_at.desc(), ReadingSession.id.desc())
            .offset(offset)
            .limit(limit)
        )
        return list((await self._session.scalars(statement)).all())

    async def update_owned(
        self, session_id: UUID, user_id: str, *, title: str | None, archived: bool | None,
    ) -> ReadingSession | None:
        statement = update(ReadingSession).where(
            ReadingSession.id == session_id, ReadingSession.user_id == user_id,
        )
        if title is not None:
            statement = statement.values(title=title)
        if archived is not None:
            archived_at = func.coalesce(ReadingSession.archived_at, func.now()) if archived else None
            statement = statement.values(archived_at=archived_at)
        return await self._session.scalar(statement.returning(ReadingSession))
