"""书籍模块的请求 / 响应 DTO。

只做序列化与契约声明，业务校验在 service 里（保证直接调用 service 也安全）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel

from app.modules.books.enums import IngestMode
from app.modules.books.models import Book as BookEntity
from app.modules.books.models import BookJob


class FileDecl(BaseModel):
    """文件声明：只声明元信息，不上传内容。"""

    name: str
    size: int
    sha256: str
    mime: str


class CreateBookRequest(BaseModel):
    """创建书籍请求（POST /v1/books，application/json）。"""

    book_id: str | None = None
    title: str | None = None
    author: str | None = None
    file: FileDecl
    skill_config: dict[str, Any] | None = None
    metadata: dict[str, Any] | None = None


class FileSummary(BaseModel):
    """响应中的文件回显。"""

    name: str
    size: int
    mime: str


class Book(BaseModel):
    """书籍资源。"""

    id: str
    title: str
    status: str
    file: FileSummary
    author: str | None = None
    ingest_error: dict[str, Any] | None = None
    metadata: dict[str, Any] | None = None
    skill_config: dict[str, Any] | None = None
    created_at: datetime | None = None

    @classmethod
    def from_entity(cls, book: BookEntity) -> "Book":
        return cls(
            id=book.id,
            title=book.title,
            status=book.status,
            file=FileSummary(
                name=book.file_name,
                size=book.file_size,
                mime=book.file_mime,
            ),
            author=book.author,
            ingest_error=book.ingest_error,
            metadata=book.extra,
            skill_config=book.skill_config,
            created_at=book.created_at,
        )


class BookStatusView(BaseModel):
    """只回显 id / status 的轻量视图。"""

    id: str
    status: str


class UploadTicket(BaseModel):
    """预签名直传凭证。"""

    url: str
    method: str
    headers: dict[str, str]
    expires_at: datetime
    max_size: int


class JobError(BaseModel):
    code: str
    message: str


class Job(BaseModel):
    """异步任务视图。"""

    id: str
    type: str
    stage: str
    progress: int
    error: JobError | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None

    @classmethod
    def from_entity(cls, job: BookJob) -> "Job":
        return cls(
            id=job.id,
            type=job.type,
            stage=job.stage,
            progress=job.progress,
            error=JobError(**job.error) if job.error else None,
            started_at=job.started_at,
            finished_at=job.finished_at,
        )


class CreateBookData(BaseModel):
    """创建结果数据（预签名直传）。"""

    book: Book
    upload: UploadTicket | None
    reused: bool


class CreateBookResponse(BaseModel):
    """创建书籍响应包络（保留给 API 层直接复用）。"""

    code: str
    message: str
    data: CreateBookData
    request_id: str


class DirectUploadData(BaseModel):
    """multipart 小文件兜底结果。"""

    book: Book
    reused: bool


class RefreshUploadData(BaseModel):
    """重新申请上传链接结果。"""

    book: Book
    upload: UploadTicket


class UploadCompleteRequest(BaseModel):
    """上传完成回执（POST .../upload/complete）。"""

    sha256: str
    size: int


class UploadCompleteData(BaseModel):
    """上传完成结果。"""

    book: BookStatusView
    job: Job


class JobData(BaseModel):
    """查询解析进度结果。"""

    job: Job
    book_status: str


class IngestRequest(BaseModel):
    """触发 / 重试解析。"""

    mode: IngestMode = IngestMode.RESUME


class IngestData(BaseModel):
    """触发解析结果。"""

    book: BookStatusView
    job: Job
