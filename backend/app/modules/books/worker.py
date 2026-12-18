"""图书导入任务的并发控制、重放检查和阶段调度。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from pymilvus.exceptions import ErrorCode, MilvusException, ParamError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from structlog.contextvars import bound_contextvars

from ai_read_harness.rag.parsing.ports import MarkdownParser
from ai_read_harness.rag.parsing.types import ParseOptions
from ai_read_harness.rag.ports import Embedder
from app.core.logging import get_logger
from app.core.settings import ChunkSettings
from app.infra.embedding.dashscope import EmbeddingError
from app.infra.queue.stream_consumer import MessageDeferred, StreamMessage
from app.infra.storage.s3 import ObjectStorageAccessDenied
from app.infra.vector.milvus import MilvusChunkIndex
from app.modules.books.enums import JobType
from app.modules.books.exceptions import BookNotFound, InvalidState, JobNotFound
from app.modules.books.indexing import index_book, slice_book
from app.modules.books.models import BookJob
from app.modules.books.ports import IngestQueue, ObjectStorage
from app.modules.books.repository import BookChunkRepository, BookJobRepository
from app.modules.books.service import BookService

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True, kw_only=True)
class BookIngestHandler:
    engine: AsyncEngine
    sessions: async_sessionmaker[AsyncSession]
    storage: ObjectStorage
    queue: IngestQueue
    parse_options: ParseOptions
    chunk_settings: ChunkSettings
    mineru_client: MarkdownParser | None
    parsed_text_dir: Path
    embedder: Embedder
    index: MilvusChunkIndex
    batch_size: int
    max_attempts: int

    async def __call__(self, message: StreamMessage) -> None:
        job_id = message.fields["job_id"]
        # 单独的事务持有书级锁，避免提交阶段进度时提前释放。
        async with self.engine.begin() as lock:
            book_id = await lock.scalar(select(BookJob.book_id).where(BookJob.id == job_id))
            if book_id is None:
                return
            acquired = await lock.scalar(
                text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"book-ingest:{book_id}"},
            )
            if not acquired:
                raise MessageDeferred()

            async with self.sessions() as session:
                latest = await BookJobRepository(session).get_latest_for_book(book_id)
                if (
                    latest is None
                    or latest.id != job_id
                    or latest.finished_at is not None
                    or latest.type not in {JobType.INGEST, JobType.REINGEST}
                ):
                    logger.info("worker_job_replay_skipped", job_id=job_id)
                    return
                await session.rollback()
                await self._ingest(message, book_id, session)

    async def _ingest(self, message: StreamMessage, book_id: str, session: AsyncSession) -> None:
        job_id = message.fields["job_id"]
        books = BookService(session, storage=self.storage, queue=self.queue)
        stage = "slice"
        try:
            with bound_contextvars(stage=stage):
                should_index = await slice_book(
                    message,
                    books=books,
                    storage=self.storage,
                    parse_options=self.parse_options,
                    chunk_settings=self.chunk_settings,
                    mineru_client=self.mineru_client,
                    parsed_text_dir=self.parsed_text_dir,
                    embedder=self.embedder,
                )
            if not should_index:
                return
            stage = "index"
            with bound_contextvars(stage=stage):
                await index_book(
                    job_id, book_id, books=books, chunks=BookChunkRepository(session),
                    embedder=self.embedder, index=self.index, batch_size=self.batch_size,
                )
        except (BookNotFound, InvalidState, JobNotFound):
            logger.info("worker_skip_unavailable_job", job_id=job_id, stage=stage, outcome="skipped")
        except Exception as error:
            if isinstance(error, EmbeddingError) and not error.retryable:
                code, message_text = "EMBEDDING_FAILED", "无法生成文本向量"
            elif isinstance(error, ObjectStorageAccessDenied):
                code, message_text = error.code, "原文存储服务暂时无法访问，请检查存储配置"
            elif isinstance(error, ParamError) or (
                isinstance(error, MilvusException) and error.code == ErrorCode.FORCE_DENY
            ):
                code, message_text = "VECTOR_WRITE_REJECTED", "向量索引服务拒绝写入"
            elif message.deliveries < self.max_attempts:
                logger.warning(
                    "worker_ingest_retry_pending", stage=stage, outcome="retry_pending",
                    error_type=type(error).__name__, error_code=getattr(error, "code", "INGEST_FAILED"),
                )
                raise
            else:
                code = "INGEST_RETRIES_EXHAUSTED"
                message_text = "导入处理多次失败，请查看 Worker 日志后重试"
            await session.rollback()
            await books.fail_job(job_id, code=code, message=message_text)
            logger.error(
                "worker_ingest_failed", stage=stage, outcome="failed", error_code=code,
                cause_code=getattr(error, "code", None), error_type=type(error).__name__,
            )
