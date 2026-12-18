"""书籍 ORM 模型"""

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.database.models import Base, CreateAtMixin, UpdateAtMixin


class Book(Base, CreateAtMixin, UpdateAtMixin):
    """书籍。

    `storage_path` 存对象存储的 key（逻辑模型里的 file_key），不是本地路径。
    """

    __tablename__ = "books"
    __table_args__ = (
        # 秒传按 (user_id, sha256) 查；不设唯一索引：同一内容允许在解析失败后重传。
        Index("ix_books_user_sha256", "user_id", "file_sha256"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    title: Mapped[str] = mapped_column(String(200))
    author: Mapped[str | None] = mapped_column(String(100))
    file_name: Mapped[str] = mapped_column(String(255))
    file_size: Mapped[int] = mapped_column(BigInteger)
    file_sha256: Mapped[str] = mapped_column(String(64))
    file_mime: Mapped[str] = mapped_column(String(100))
    storage_path: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(
        String(30),
        default="draft",
        server_default="draft",
        index=True,
    )
    # 解析失败原因：{"code": "ENCRYPTED_PDF", "message": "..."}
    ingest_error: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # 该书解释范式（发散度、文本锚定强度等）
    skill_config: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # metadata 在 Declarative 里保留给 MetaData：类级 Book.metadata 取到的是 MetaData 对象而不是本列。
    # SQLAlchemy 2.1 起仅发 SAWarning，2.0.x 及更早直接抛 InvalidRequestError。
    # 故 Python 属性名让位为 extra，库表列名仍保持 metadata。
    extra: Mapped[dict[str, Any] | None] = mapped_column("metadata", JSONB)

    def __repr__(self) -> str:
        return f"<Book id={self.id!r} title={self.title!r} status={self.status!r}>"


class BookIdCounter(Base):
    __tablename__ = "book_id_counters"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    last_number: Mapped[int] = mapped_column(BigInteger, nullable=False)


class BookJob(Base, CreateAtMixin, UpdateAtMixin):
    """书本 ingest / purge 异步任务。

    状态不单独建列：`finished_at is None` 为进行中（含排队），
    `error is None and finished_at is not None` 为成功，`error != None` 为失败。
    """

    __tablename__ = "book_jobs"
    __table_args__ = (
        Index("ix_book_jobs_book_created", "book_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    book_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("books.id", ondelete="CASCADE"),
        index=True,
    )
    type: Mapped[str] = mapped_column(String(20))
    stage: Mapped[str] = mapped_column(
        String(20),
        default="parse",
        server_default="parse",
    )
    progress: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
    )
    mode: Mapped[str] = mapped_column(
        String(10),
        default="resume",
        server_default="resume",
    )
    error: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    def __repr__(self) -> str:
        return (
            f"<BookJob id={self.id!r} book_id={self.book_id!r} "
            f"stage={self.stage!r} progress={self.progress!r}>"
        )


class BookParsedText(Base):
    __tablename__ = "book_parsed_texts"

    book_id: Mapped[str] = mapped_column(
        Text, ForeignKey("books.id", ondelete="CASCADE"), primary_key=True
    )
    job_id: Mapped[str] = mapped_column(String(32))
    parser: Mapped[str] = mapped_column(String(32))
    page_count: Mapped[int | None] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)


class BookChunk(Base):
    __tablename__ = "book_chunks"

    book_id: Mapped[str] = mapped_column(
        Text, ForeignKey("books.id", ondelete="CASCADE"), primary_key=True
    )
    ord: Mapped[int] = mapped_column(Integer, primary_key=True)
    text: Mapped[str] = mapped_column(Text)
    heading_path: Mapped[list[str]] = mapped_column(JSONB)
    page_start: Mapped[int | None] = mapped_column(Integer)
    page_end: Mapped[int | None] = mapped_column(Integer)
    char_start: Mapped[int] = mapped_column(BigInteger)
    char_end: Mapped[int] = mapped_column(BigInteger)
    page_spans: Mapped[list[dict[str, int]]] = mapped_column(JSONB)
    strategy_version: Mapped[str] = mapped_column(String(32))
