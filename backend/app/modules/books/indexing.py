"""Process an ingest message from parsing through verified vector indexing."""

from collections import defaultdict
from pathlib import Path

from structlog import get_logger

from app.core.settings import APP_ROOT, ChunkSettings
from ai_read_harness.rag.chunking.options import ChunkingOptions
from ai_read_harness.rag.parsing.ports import MarkdownParser
from app.infra.embedding.dashscope import EmbeddingError
from app.infra.queue.stream_consumer import StreamMessage
from app.infra.vector.milvus import MilvusChunkIndex, VectorWriteError
from app.modules.books.constants import CHUNKS_SAVED_PROGRESS
from app.modules.books.enums import JobStage, JobType
from app.modules.books.exceptions import BookNotFound, InvalidState, JobNotFound
from app.modules.books.ports import ObjectStorage
from app.modules.books.repository import BookChunkRepository
from app.modules.books.service import BookService
from ai_read_harness.rag.chunking.chunker import chunk_document
from ai_read_harness.rag.parsing.errors import EmptyDocumentError, ParseError
from ai_read_harness.rag.parsing.registry import parse_document
from ai_read_harness.rag.parsing.types import ParsedDocument, ParseInput, ParseOptions
from ai_read_harness.rag.ports import Embedder

logger = get_logger(__name__)
VECTORS_WRITTEN_PROGRESS = 99
_PARSE_MESSAGES = {
    "ENCRYPTED_PDF": "PDF 有密码保护，无法解析",
    "INVALID_PDF": "PDF 无法打开，文件可能已损坏",
    "TOO_MANY_PAGES": "PDF 页数超过上限",
    "NO_TEXT_LAYER": "文档没有可提取的文字层",
    "UNSUPPORTED_ENCODING": "文本编码无法识别",
    "EMPTY_DOCUMENT": "文件内容为空",
    "UNSUPPORTED_FORMAT": "暂不支持该文件类型",
    "MINERU_AUTH_FAILED": "文档解析服务鉴权失败",
}


def _render_parsed_text(document: ParsedDocument) -> str:
    parts = []
    if document.page_count is not None and all(block.page is not None for block in document.blocks):
        pages: dict[int | None, list[str]] = defaultdict(list)
        for block in document.blocks:
            pages[block.page].append(block.text)
        for page in range(1, document.page_count + 1):
            parts.append(f"【第 {page} 页】")
            parts.extend(pages.get(page, ()))
    else:
        parts.extend(block.text for block in document.blocks)
    return ("\n\n".join(parts) + "\n").replace("\x00", "\ufffd")


async def slice_book(
    message: StreamMessage,
    *,
    books: BookService,
    storage: ObjectStorage,
    parse_options: ParseOptions,
    chunk_settings: ChunkSettings,
    mineru_client: MarkdownParser | None = None,
    embedder: Embedder | None = None,
    parsed_text_dir: Path = APP_ROOT.parent / "output" / "pdf",
) -> bool:
    """Return whether the worker should proceed to indexing."""
    job_id = message.fields["job_id"]
    try:
        context = await books.get_job_context(job_id)
        if context.job_type not in {JobType.INGEST, JobType.REINGEST}:
            logger.warning(
                "worker_skip_unsupported_job", job_id=job_id, job_type=context.job_type
            )
            return False
        job = await books.begin_job(job_id)
        if job.finished_at is not None:
            return False
        if job.progress >= CHUNKS_SAVED_PROGRESS:
            return True

        data = await storage.get(key=context.storage_path)
        if data is None:
            await books.fail_job(
                job_id,
                code="SOURCE_NOT_FOUND",
                message="对象存储中找不到原文",
                before_progress=CHUNKS_SAVED_PROGRESS,
            )
            return False

        document = await parse_document(
            ParseInput(context.book_id, context.file_name, context.file_mime, data),
            options=parse_options, mineru_client=mineru_client,
        )
        if document.page_count is not None:
            try:
                saved = await books.save_job_parsed_text(
                    job_id,
                    parser=document.parser,
                    page_count=document.page_count,
                    text=_render_parsed_text(document),
                    output_dir=parsed_text_dir,
                )
            except OSError:
                logger.exception("parsed_text_export_failed", job_id=job_id)
                await books.fail_job(
                    job_id,
                    code="PARSED_TEXT_EXPORT_FAILED",
                    message="无法写入 PDF 解析文本",
                    before_progress=CHUNKS_SAVED_PROGRESS,
                )
                return False
            if not saved:
                return False
        ingest = (context.skill_config or {}).get("ingest")
        if isinstance(ingest, dict):
            semantic = ingest.get("semantic_chunking")
            if isinstance(semantic, bool):
                chunk_settings = chunk_settings.model_copy(
                    update={"semantic_enabled": semantic}
                )
        if chunk_settings.semantic_enabled and embedder is None:
            logger.warning("worker_embedding_unconfigured", job_id=job_id)

        chunks = await chunk_document(document, ChunkingOptions(**chunk_settings.model_dump()), embedder=embedder)
        if not chunks:
            raise EmptyDocumentError()
        await books.save_job_chunks(job_id, chunks)
        return True
    except (BookNotFound, InvalidState, JobNotFound):
        logger.info("worker_skip_unavailable_job", job_id=job_id)
        return False
    except ParseError as error:
        if error.retryable:
            raise
        await books.fail_job(
            job_id,
            code=error.code,
            message=_PARSE_MESSAGES.get(error.code, "无法解析文档"),
            before_progress=CHUNKS_SAVED_PROGRESS,
        )
        logger.warning("worker_stage_failed", error_code=error.code, outcome="permanent_failure")
        return False
    except EmbeddingError as error:
        if error.retryable:
            raise
        await books.fail_job(
            job_id,
            code="EMBEDDING_FAILED",
            message="无法生成文本向量",
            before_progress=CHUNKS_SAVED_PROGRESS,
        )
        logger.warning("worker_stage_failed", error_code="EMBEDDING_FAILED", outcome="permanent_failure")
        return False


async def index_book(
    job_id: str,
    book_id: str,
    *,
    books: BookService,
    chunks: BookChunkRepository,
    embedder: Embedder,
    index: MilvusChunkIndex,
    batch_size: int,
) -> None:
    job = await books.begin_job(job_id)
    if job.finished_at is not None:
        return
    if job.progress < CHUNKS_SAVED_PROGRESS:
        raise RuntimeError("Cannot index before the slicing checkpoint")
    stage = job.stage
    progress = job.progress
    if stage == JobStage.INDEX and progress == VECTORS_WRITTEN_PROGRESS:
        orders = await chunks.list_orders(book_id)
        if not orders:
            raise RuntimeError("No saved chunks to index")
        try:
            await index.reconcile(book_id, orders)
        except VectorWriteError:
            logger.warning("worker_rebuild_incomplete_index", job_id=job_id)
        else:
            await books.finish_job(job_id)
            return

    total = await chunks.count(book_id)
    if total == 0:
        raise RuntimeError("No saved chunks to index")
    if stage == JobStage.SLICE:
        await books.update_job_progress(job_id, stage=JobStage.EMBED, progress=progress)
        stage = JobStage.EMBED

    orders = []
    while batch := await chunks.read_batch(
        book_id, after=orders[-1] if orders else None, limit=batch_size
    ):
        batch_orders, texts = zip(*batch, strict=True)
        vectors = await embedder.embed(texts)
        if stage != JobStage.INDEX:
            await books.update_job_progress(job_id, stage=JobStage.INDEX, progress=progress)
            stage = JobStage.INDEX
        await index.upsert(book_id, batch_orders, vectors)
        orders.extend(batch_orders)
        progress_range = VECTORS_WRITTEN_PROGRESS - CHUNKS_SAVED_PROGRESS
        next_progress = CHUNKS_SAVED_PROGRESS + progress_range * len(orders) // total
        if len(orders) > total:
            raise RuntimeError("Saved chunks changed during indexing")
        if next_progress > progress:
            await books.update_job_progress(job_id, stage=JobStage.INDEX, progress=next_progress)
            progress = next_progress

    if len(orders) != total:
        raise RuntimeError("Saved chunks changed during indexing")
    await index.reconcile(book_id, orders)
    await books.finish_job(job_id)
