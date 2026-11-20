"""书籍数据访问层

约定：
- 只做数据访问，**不 commit**。事务边界由 service 掌握。
- 返回 ORM 实体，不转 DTO —— 序列化是 schema 层的事。
- 创建走 ON CONFLICT，弱网重试不会撞 IntegrityError。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.books.enums import BookStatus, JobStage
from app.modules.books.models import Book, BookJob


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
    ) -> Sequence[Book]:
        stmt = (
            select(Book)
            .where(Book.user_id == user_id)
            .order_by(Book.created_at.desc(), Book.id.desc())
        )
        if status is not None:
            stmt = stmt.where(Book.status == status)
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
