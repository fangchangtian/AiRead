"""书籍数据访问层

约定：
- 只做数据访问，**不 commit**。事务边界由 service 掌握。
- 返回 ORM 实体，不转 DTO —— 序列化是 schema 层的事。
- 创建走 ON CONFLICT，弱网重试不会撞 IntegrityError。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime
from typing import Any

from sqlalchemy import case, delete, func, insert, or_, select, true, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.modules.books.enums import BookStatus, JobStage, JobType
from app.modules.books.models import Book, BookChunk, BookIdCounter, BookJob, BookParsedText
from ai_read_harness.rag.chunking.models import Chunk

_CHUNK_INSERT_BATCH_SIZE = 32


class BookParsedTextRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, book_id: str) -> BookParsedText | None:
        return await self._session.get(BookParsedText, book_id)

    async def save(
        self, book_id: str, job_id: str, parser: str, page_count: int | None, text: str
    ) -> None:
        values = dict(job_id=job_id, parser=parser, page_count=page_count, text=text)
        statement = pg_insert(BookParsedText).values(book_id=book_id, **values)
        await self._session.execute(
            statement.on_conflict_do_update(index_elements=[BookParsedText.book_id], set_=values)
        )


class BookChunkRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def count(self, book_id: str) -> int:
        statement = select(func.count()).select_from(BookChunk).where(BookChunk.book_id == book_id)
        return (await self._session.execute(statement)).scalar_one()

    async def read_document_page(
        self, book_id: str, *, start: int, limit: int
    ) -> Sequence[BookChunk]:
        statement = (
            select(BookChunk)
            .where(BookChunk.book_id == book_id, BookChunk.ord >= start)
            .order_by(BookChunk.ord)
            .limit(limit)
        )
        return (await self._session.scalars(statement)).all()

    async def list_orders(self, book_id: str) -> list[int]:
        statement = select(BookChunk.ord).where(BookChunk.book_id == book_id).order_by(BookChunk.ord)
        return list((await self._session.scalars(statement)).all())

    async def read_batch(
        self, book_id: str, *, after: int | None, limit: int
    ) -> list[tuple[int, str]]:
        statement = select(BookChunk.ord, BookChunk.text).where(BookChunk.book_id == book_id)
        if after is not None:
            statement = statement.where(BookChunk.ord > after)
        result = await self._session.execute(statement.order_by(BookChunk.ord).limit(limit))
        return [(order, content) for order, content in result]

    async def get_by_orders(self, book_id: str, orders: Sequence[int]) -> list[BookChunk]:
        statement = select(BookChunk).where(
            BookChunk.book_id == book_id, BookChunk.ord.in_(orders)
        ).execution_options(populate_existing=True)
        return list((await self._session.scalars(statement)).all())

    async def search_keywords(
        self, book_id: str, user_id: str, query: str, *, limit: int, use_trigram: bool
    ) -> list[tuple[BookChunk, float]] | None:
        """Return None if the book is unavailable, or ranked hits from the same snapshot."""
        if use_trigram:
            pattern = query.replace("!", "!!").replace("%", "!%").replace("_", "!_")
            matches = BookChunk.text.like(f"%{pattern}%", escape="!")
        else:
            matches = func.strpos(BookChunk.text, query) > 0

        score = case((BookChunk.text == query, 2.0), else_=1.0).label("score")
        candidates = (
            select(BookChunk, score)
            .where(BookChunk.book_id == Book.id, matches)
            .correlate(Book)
            .order_by(score.desc(), BookChunk.ord)
            .limit(limit)
            .lateral("keyword_hits")
        )
        chunk = aliased(BookChunk, candidates)
        statement = (
            select(chunk, candidates.c.score)
            .select_from(Book)
            .outerjoin(candidates, true())
            .where(Book.id == book_id, Book.user_id == user_id, Book.status == BookStatus.READY)
            .order_by(candidates.c.score.desc(), chunk.ord)
        )
        rows = (await self._session.execute(statement)).all()
        if not rows:
            return None
        return [(hit, value) for hit, value in rows if hit is not None]

    async def replace(self, book_id: str, chunks: Sequence[Chunk]) -> None:
        await self._session.execute(delete(BookChunk).where(BookChunk.book_id == book_id))
        # Submit bounded multi-row statements rather than one large executemany.
        # The service rolls back the entire replacement if any batch fails.
        for offset in range(0, len(chunks), _CHUNK_INSERT_BATCH_SIZE):
            batch = chunks[offset:offset + _CHUNK_INSERT_BATCH_SIZE]
            rows = [{"book_id": book_id, **asdict(chunk)} for chunk in batch]
            result = await self._session.execute(
                insert(BookChunk).values(rows).returning(BookChunk.ord)
            )
            if len(result.scalars().all()) != len(rows):
                raise RuntimeError("PostgreSQL did not return every inserted chunk")


def _book_insert_values(book: Book) -> dict[str, Any]:
    """把 ORM 实体摊成 insert values；`metadata` 列对应 Python 属性 `extra`。"""
    return {
        "id": book.id,
        "user_id": book.user_id,
        "title": book.title,
        "author": book.author,
        "file_name": book.file_name,
        "file_size": book.file_size,
        "file_sha256": book.file_sha256,
        "file_mime": book.file_mime,
        "storage_path": book.storage_path,
        "status": book.status,
        "ingest_error": book.ingest_error,
        "skill_config": book.skill_config,
        "metadata": book.extra,
    }


def _job_insert_values(job: BookJob) -> dict[str, Any]:
    return {
        "id": job.id,
        "book_id": job.book_id,
        "type": job.type,
        "stage": job.stage,
        "progress": job.progress,
        "mode": job.mode,
        "error": job.error,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
    }


class BookRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_ready_index_version(
        self, book_id: str, user_id: str
    ) -> tuple[datetime, str | None] | None:
        # Read status and job ID in one statement, bypassing the ORM identity map.
        latest_ingest = (
            select(BookJob.id)
            .where(BookJob.book_id == Book.id, BookJob.type.in_([JobType.INGEST, JobType.REINGEST]))
            .order_by(BookJob.created_at.desc(), BookJob.id.desc())
            .limit(1)
            .scalar_subquery()
        )
        statement = select(Book.updated_at, latest_ingest).where(
            Book.id == book_id, Book.user_id == user_id, Book.status == BookStatus.READY
        )
        row = (await self._session.execute(statement)).one_or_none()
        if row is None:
            return None
        return row[0], row[1]

    async def next_book_number(self, user_id: str) -> int:
        """原子分配当前用户的下一个书籍编号。"""
        stmt = (
            pg_insert(BookIdCounter)
            .values(user_id=user_id, last_number=1)
            .on_conflict_do_update(
                index_elements=[BookIdCounter.user_id],
                set_={"last_number": BookIdCounter.last_number + 1},
            )
            .returning(BookIdCounter.last_number)
        )
        return (await self._session.execute(stmt)).scalar_one()

    async def get(self, book_id: str) -> Book | None:
        return await self._session.get(Book, book_id)

    async def get_for_update(self, book_id: str) -> Book | None:
        """状态流转前加行锁，防止 complete / ingest / delete 并发踩踏。"""
        stmt = select(Book).where(Book.id == book_id).with_for_update()
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def exists(self, book_id: str) -> bool:
        stmt = select(Book.id).where(Book.id == book_id)
        return (await self._session.execute(stmt)).scalar_one_or_none() is not None

    async def find_by_sha256(
        self,
        user_id: str,
        sha256: str,
        *,
        status: str = BookStatus.READY,
    ) -> Book | None:
        """秒传查询：同用户下指定状态、内容 hash 相同的最新一本。"""
        stmt = (
            select(Book)
            .where(
                Book.user_id == user_id,
                Book.file_sha256 == sha256,
                Book.status == status,
            )
            .order_by(Book.created_at.desc(), Book.id.desc())
            .limit(1)
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def count_for_user(
        self,
        user_id: str,
        *,
        exclude_statuses: Sequence[str] = (
            BookStatus.DELETED,
            BookStatus.PURGED,
        ),
    ) -> int:
        stmt = select(func.count()).select_from(Book).where(Book.user_id == user_id)
        if exclude_statuses:
            stmt = stmt.where(Book.status.notin_(exclude_statuses))
        return (await self._session.execute(stmt)).scalar_one()

    async def create_if_absent(self, book: Book) -> Book | None:
        """幂等插入。

        返回新建的 ORM 实体（带数据库默认值，如 created_at）；
        返回 None 表示 id 已存在（弱网重试 / 并发创建）。
        """
        stmt = (
            pg_insert(Book)
            .values(**_book_insert_values(book))
            .on_conflict_do_nothing(index_elements=[Book.id])
            .returning(Book)
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def update_status(self, book_id: str, status: str) -> Book | None:
        stmt = (
            update(Book)
            .where(Book.id == book_id)
            .values(status=status)
            .returning(Book)
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def mark_uploaded(
        self,
        book_id: str,
        storage_path: str,
    ) -> Book | None:
        """文件已落到对象存储：记录 key、状态转 uploaded（等待显式 ingest）。"""
        stmt = (
            update(Book)
            .where(Book.id == book_id)
            .values(
                status=BookStatus.UPLOADED,
                storage_path=storage_path,
                ingest_error=None,
            )
            .returning(Book)
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def begin_ingest(self, book_id: str) -> Book | None:
        """进入解析：清空上一次失败原因，状态转 parsing。"""
        stmt = (
            update(Book)
            .where(Book.id == book_id)
            .values(status=BookStatus.PARSING, ingest_error=None)
            .returning(Book)
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def mark_ready(self, book_id: str) -> Book | None:
        """解析成功：状态转 ready，清空失败原因。"""
        stmt = (
            update(Book)
            .where(Book.id == book_id)
            .values(status=BookStatus.READY, ingest_error=None)
            .returning(Book)
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def mark_failed(
        self,
        book_id: str,
        error: dict[str, Any],
    ) -> Book | None:
        """解析失败：落 ingest_error 供前端展示。"""
        stmt = (
            update(Book)
            .where(Book.id == book_id)
            .values(status=BookStatus.FAILED, ingest_error=error)
            .returning(Book)
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def list_page(
        self,
        user_id: str,
        *,
        limit: int = 20,
        offset: int = 0,
        status: str | None = None,
        q: str | None = None,
        exclude_hidden: bool = False,
    ) -> Sequence[Book]:
        stmt = (
            select(Book)
            .where(Book.user_id == user_id)
            .order_by(Book.created_at.desc(), Book.id.desc())
        )
        if status is not None:
            stmt = stmt.where(Book.status == status)
        if exclude_hidden:
            stmt = stmt.where(Book.status.not_in((BookStatus.DELETED, BookStatus.PURGED)))
        if q:
            pattern = f"%{q}%"
            stmt = stmt.where(
                or_(Book.title.ilike(pattern), Book.author.ilike(pattern))
            )
        stmt = stmt.limit(limit).offset(offset)
        return (await self._session.execute(stmt)).scalars().all()

    async def count(
        self,
        user_id: str,
        *,
        status: str | None = None,
        q: str | None = None,
    ) -> int:
        stmt = select(func.count()).select_from(Book).where(Book.user_id == user_id)
        if status is not None:
            stmt = stmt.where(Book.status == status)
        if q:
            pattern = f"%{q}%"
            stmt = stmt.where(
                or_(Book.title.ilike(pattern), Book.author.ilike(pattern))
            )
        return (await self._session.execute(stmt)).scalar_one()

    async def delete(self, book_id: str, user_id: str) -> tuple[bool, str | None]:
        """物理删除（purge 用）。

        返回 (是否删除, 对象路径)。路径供调用方清理存储；draft 阶段可能为 None。
        """
        stmt = (
            delete(Book)
            .where(Book.id == book_id, Book.user_id == user_id)
            .returning(Book.storage_path)
        )
        row = (await self._session.execute(stmt)).first()
        return (row is not None, row[0] if row else None)


class BookJobRepository:
    """book_jobs 数据访问。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, job: BookJob) -> BookJob:
        stmt = pg_insert(BookJob).values(**_job_insert_values(job)).returning(BookJob)
        return (await self._session.execute(stmt)).scalar_one()

    async def get(self, job_id: str) -> BookJob | None:
        return await self._session.get(BookJob, job_id)

    async def get_for_update(self, job_id: str) -> BookJob | None:
        """worker 上报进度前锁行，避免并发上报把 progress 写回退。"""
        stmt = select(BookJob).where(BookJob.id == job_id).with_for_update()
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def get_latest_for_book(self, book_id: str) -> BookJob | None:
        stmt = (
            select(BookJob)
            .where(BookJob.book_id == book_id)
            .order_by(BookJob.created_at.desc(), BookJob.id.desc())
            .limit(1)
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def get_active_for_book(self, book_id: str) -> BookJob | None:
        """进行中（含排队）：finished_at 为空。"""
        stmt = (
            select(BookJob)
            .where(BookJob.book_id == book_id, BookJob.finished_at.is_(None))
            .order_by(BookJob.created_at.desc(), BookJob.id.desc())
            .limit(1)
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def mark_started(self, job_id: str, at: datetime) -> BookJob | None:
        stmt = (
            update(BookJob)
            .where(BookJob.id == job_id, BookJob.finished_at.is_(None))
            .values(started_at=func.coalesce(BookJob.started_at, at))
            .returning(BookJob)
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def update_progress(
        self,
        job_id: str,
        *,
        stage: str,
        progress: int,
    ) -> BookJob | None:
        stmt = (
            update(BookJob)
            .where(BookJob.id == job_id, BookJob.finished_at.is_(None))
            .values(stage=stage, progress=progress)
            .returning(BookJob)
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def finish(self, job_id: str, at: datetime) -> BookJob | None:
        stmt = (
            update(BookJob)
            .where(BookJob.id == job_id, BookJob.finished_at.is_(None))
            .values(
                stage=JobStage.DONE.value,
                progress=100,
                finished_at=at,
                error=None,
            )
            .returning(BookJob)
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def fail(
        self,
        job_id: str,
        *,
        error: dict[str, Any],
        at: datetime,
    ) -> BookJob | None:
        stmt = (
            update(BookJob)
            .where(BookJob.id == job_id, BookJob.finished_at.is_(None))
            .values(error=error, finished_at=at)
            .returning(BookJob)
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()
