from types import SimpleNamespace
from unittest.mock import AsyncMock

import pymupdf
import pytest

from app.core.settings import ChunkSettings
from app.infra.queue.stream_consumer import StreamMessage
from app.infra.storage.memory import InMemoryObjectStorage
from app.modules.books.constants import CHUNKS_SAVED_PROGRESS
from ai_read_harness.rag.parsing.types import ParseOptions
from ai_read_harness.rag.parsing.errors import PermanentParseError, RetryableParseError
from app.modules.books.indexing import slice_book
from app.worker.loop import WorkerLoop


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("strategy", "version"),
    [("legacy", "structure-v1"), ("paragraph-v2", "paragraph-structure-v2")],
)
async def test_worker_slices_a_text_pdf_across_two_pages_and_skips_duplicate(
    strategy, version, tmp_path
):
    storage = InMemoryObjectStorage()
    with pymupdf.open() as pdf:
        for text in (
            "How does the speaker describe this idea?",
            "The explanation starts on the next page of the lecture.",
        ):
            pdf.new_page().insert_text((72, 100), text)
        data = pdf.tobytes()
    await storage.put(key="lecture", data=data, content_type="application/pdf")
    job = SimpleNamespace(finished_at=None, progress=0)
    books = SimpleNamespace(
        get_job_context=AsyncMock(
            return_value=SimpleNamespace(
                job_type="ingest",
                book_id="bk_test",
                storage_path="lecture",
                file_name="lecture.pdf",
                file_mime="application/pdf",
                skill_config=None,
            )
        ),
        begin_job=AsyncMock(return_value=job),
        fail_job=AsyncMock(),
        save_job_parsed_text=AsyncMock(return_value=True),
        save_job_chunks=AsyncMock(),
    )
    kwargs = {
        "books": books,
        "storage": storage,
        "parse_options": ParseOptions(),
        "parsed_text_dir": tmp_path,
        "chunk_settings": ChunkSettings.model_construct(
            strategy=strategy, semantic_enabled=False
        ),
    }
    message = StreamMessage("1-0", {"job_id": "job_test"})
    await slice_book(message, **kwargs)
    books.save_job_parsed_text.assert_awaited_once_with(
        "job_test",
        parser="pymupdf",
        page_count=2,
        text=(
            "【第 1 页】\n\nHow does the speaker describe this idea?\n\n"
            "【第 2 页】\n\nThe explanation starts on the next page of the lecture.\n"
        ),
        output_dir=tmp_path,
    )
    job_id, chunks = books.save_job_chunks.call_args.args
    assert job_id == "job_test"
    assert len(chunks) == 1
    assert chunks[0].strategy_version == version
    assert [span.page for span in chunks[0].page_spans] == [1, 2]
    assert "speaker describe" in chunks[0].text
    assert "next page" in chunks[0].text

    job.progress = CHUNKS_SAVED_PROGRESS
    await slice_book(message, **kwargs)
    books.save_job_chunks.assert_awaited_once()
    assert books.save_job_parsed_text.await_count == 1
    books.fail_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_transient_parse_failure_stays_pending_and_permanent_failure_commits_before_ack(monkeypatch):
    books = SimpleNamespace(
        get_job_context=AsyncMock(return_value=SimpleNamespace(
            job_type="ingest", book_id="bk_test", storage_path="source",
            file_name="source.pdf", file_mime="application/pdf",
        )),
        begin_job=AsyncMock(return_value=SimpleNamespace(finished_at=None, progress=0)),
        fail_job=AsyncMock(),
    )
    parser = AsyncMock(side_effect=[
        RetryableParseError("upstream temporary failure"),
        PermanentParseError("raw provider payload", code="MINERU_REJECTED"),
    ])
    monkeypatch.setattr("app.modules.books.indexing.parse_document", parser)
    message = StreamMessage("1-0", {"job_id": "job_test"})
    consumer = SimpleNamespace(
        claim_idle=AsyncMock(side_effect=[[], [StreamMessage("1-0", message.fields, deliveries=2)]]),
        read_new=AsyncMock(side_effect=[[message], []]),
        ack=AsyncMock(),
    )

    async def ack_after_commit(message_id):
        books.fail_job.assert_awaited_once_with(
            "job_test", code="MINERU_REJECTED", message="无法解析文档",
            before_progress=CHUNKS_SAVED_PROGRESS,
        )

    consumer.ack.side_effect = ack_after_commit

    async def handle(delivery):
        should_index = await slice_book(
            delivery, books=books, storage=SimpleNamespace(get=AsyncMock(return_value=b"file")),
            parse_options=ParseOptions(), chunk_settings=ChunkSettings(),
        )
        assert should_index is False

    loop = WorkerLoop(consumer, handle, claim_idle_ms=100)
    assert await loop.run_once() == 0
    books.fail_job.assert_not_awaited()
    consumer.ack.assert_not_awaited()
    assert await loop.run_once() == 1
    consumer.ack.assert_awaited_once_with("1-0")
