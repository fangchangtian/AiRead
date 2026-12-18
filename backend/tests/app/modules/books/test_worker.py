"""图书任务处理器与消费循环之间的确认约定。"""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from pymilvus.exceptions import ParamError
from structlog.contextvars import get_contextvars
from structlog.testing import capture_logs

from app.infra.embedding.dashscope import EmbeddingError
from app.infra.queue.stream_consumer import StreamMessage
from app.infra.storage.s3 import ObjectStorageAccessDenied
from app.modules.books import worker
from app.modules.books.models import BookJob
from app.worker.loop import WorkerLoop


@pytest.fixture
def ingest(monkeypatch, tmp_path):
    engine = MagicMock()
    lock = engine.begin.return_value.__aenter__.return_value
    lock.scalar = AsyncMock(side_effect=["book", True])
    sessions = MagicMock()
    session = sessions.return_value.__aenter__.return_value
    latest = BookJob(id="job", book_id="book", type="ingest")
    monkeypatch.setattr(worker.BookJobRepository, "get_latest_for_book", AsyncMock(return_value=latest))
    monkeypatch.setattr(worker.BookService, "fail_job", AsyncMock())
    monkeypatch.setattr(worker, "slice_book", AsyncMock(return_value=True))
    monkeypatch.setattr(worker, "index_book", AsyncMock())
    handler = worker.BookIngestHandler(
        engine=engine, sessions=sessions, storage=MagicMock(), queue=MagicMock(),
        parse_options=MagicMock(), chunk_settings=MagicMock(), mineru_client=None,
        parsed_text_dir=tmp_path, embedder=MagicMock(), index=MagicMock(),
        batch_size=12, max_attempts=2,
    )
    consumer = AsyncMock()

    async def consume(deliveries=1):
        consumer.read_new.return_value = [StreamMessage("1-0", {"job_id": "job"}, deliveries)]
        return await WorkerLoop(consumer, handler).run_once()

    return consume, consumer, lock, session


async def test_lock_contention_defers_without_ack_or_failure(ingest):
    consume, consumer, lock, _ = ingest
    lock.scalar.side_effect = ["book", False]
    with capture_logs() as events:
        assert await consume(deliveries=2) == 0
    assert lock.scalar.await_args.args[1] == {"key": "book-ingest:book"}
    assert [event["event"] for event in events] == ["worker_message_deferred"]
    worker.BookJobRepository.get_latest_for_book.assert_not_awaited()
    worker.BookService.fail_job.assert_not_awaited()
    consumer.ack.assert_not_awaited()


@pytest.mark.parametrize("case", ["missing", "no_latest", "superseded", "finished", "purge"])
async def test_skip_ineligible_job_and_ack(ingest, case):
    consume, consumer, lock, _ = ingest
    latest = worker.BookJobRepository.get_latest_for_book
    if case == "missing":
        lock.scalar.side_effect = [None]
    elif case == "no_latest":
        latest.return_value = None
    elif case == "superseded":
        latest.return_value.id = "newer"
    elif case == "finished":
        latest.return_value.finished_at = datetime.now(UTC)
    else:
        latest.return_value.type = "purge"
    assert await consume() == 1
    worker.slice_book.assert_not_awaited()
    worker.index_book.assert_not_awaited()
    consumer.ack.assert_awaited_once_with("1-0")


@pytest.mark.parametrize("should_index", [True, False])
async def test_reingest_stages_before_ack(ingest, should_index):
    consume, consumer, _, _ = ingest
    worker.BookJobRepository.get_latest_for_book.return_value.type = "reingest"
    stages = []

    async def stage(*args, **kwargs):
        stages.append(get_contextvars()["stage"])
        return should_index

    worker.slice_book.side_effect = stage
    worker.index_book.side_effect = stage
    assert await consume() == 1
    assert stages == (["slice", "index"] if should_index else ["slice"])
    if should_index:
        assert worker.index_book.await_args.args == ("job", "book")
        assert worker.index_book.await_args.kwargs["batch_size"] == 12
    consumer.ack.assert_awaited_once_with("1-0")


async def test_transient_error_remains_pending(ingest):
    consume, consumer, _, _ = ingest
    worker.index_book.side_effect = EmbeddingError("busy", retryable=True)
    assert await consume() == 0
    worker.BookService.fail_job.assert_not_awaited()
    consumer.ack.assert_not_awaited()


@pytest.mark.parametrize(("error", "deliveries", "expected"), [
    (EmbeddingError("invalid"), 1, "EMBEDDING_FAILED"),
    (ObjectStorageAccessDenied("denied"), 1, "STORAGE_ACCESS_DENIED"),
    (ParamError(message="invalid"), 1, "VECTOR_WRITE_REJECTED"),
    (OSError("timeout"), 2, "INGEST_RETRIES_EXHAUSTED"),
])
async def test_failure_recorded_before_ack(ingest, error, deliveries, expected):
    consume, consumer, _, session = ingest
    events = []
    session.rollback.side_effect = lambda: events.append("rollback")
    worker.slice_book.side_effect = error
    worker.BookService.fail_job.side_effect = lambda job_id, **kw: events.append((job_id, kw["code"]))
    consumer.ack.side_effect = lambda message_id: events.append(message_id)
    assert await consume(deliveries) == 1
    assert events == ["rollback", "rollback", ("job", expected), "1-0"]
    worker.index_book.assert_not_awaited()


async def test_failure_to_save_terminal_state_keeps_message_pending(ingest):
    consume, consumer, _, _ = ingest
    worker.index_book.side_effect = OSError("timeout")
    worker.BookService.fail_job.side_effect = OSError("database unavailable")
    assert await consume(deliveries=2) == 0
    worker.BookService.fail_job.assert_awaited_once()
    consumer.ack.assert_not_awaited()
