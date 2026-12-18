from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

from app.infra.vector.milvus import VectorWriteError
from app.modules.books.enums import JobStage
from app.modules.books.indexing import index_book


@pytest.fixture
def dependencies():
    return {
        "books": SimpleNamespace(
            begin_job=AsyncMock(return_value=SimpleNamespace(
                finished_at=None, stage=JobStage.SLICE, progress=55,
            )),
            update_job_progress=AsyncMock(),
            finish_job=AsyncMock(),
        ),
        "chunks": SimpleNamespace(
            count=AsyncMock(return_value=2),
            list_orders=AsyncMock(return_value=[2, 8]),
            read_batch=AsyncMock(side_effect=[[(2, "first")], [(8, "second")], []]),
        ),
        "embedder": SimpleNamespace(embed=AsyncMock(return_value=[[1.0]])),
        "index": SimpleNamespace(upsert=AsyncMock(), reconcile=AsyncMock()),
        "batch_size": 1,
    }


@pytest.mark.asyncio
async def test_saved_chunks_are_indexed_before_finishing(dependencies):
    books = dependencies["books"]
    index = dependencies["index"]
    index.reconcile.side_effect = lambda *_: books.finish_job.assert_not_awaited()

    await index_book("job", "book", **dependencies)

    assert index.upsert.await_args_list == [
        call("book", (2,), [[1.0]]), call("book", (8,), [[1.0]]),
    ]
    assert books.update_job_progress.await_args_list == [
        call("job", stage=JobStage.EMBED, progress=55),
        call("job", stage=JobStage.INDEX, progress=55),
        call("job", stage=JobStage.INDEX, progress=77),
        call("job", stage=JobStage.INDEX, progress=99),
    ]
    index.reconcile.assert_awaited_once_with("book", [2, 8])
    books.finish_job.assert_awaited_once_with("job")


@pytest.mark.asyncio
async def test_retry_replays_batches_without_rolling_progress_back(dependencies):
    books = dependencies["books"]
    index = dependencies["index"]
    index.upsert.side_effect = [None, RuntimeError("temporary failure")]

    with pytest.raises(RuntimeError, match="temporary failure"):
        await index_book("job", "book", **dependencies)
    books.finish_job.assert_not_awaited()

    books.begin_job.return_value = SimpleNamespace(
        finished_at=None, stage=JobStage.INDEX, progress=77,
    )
    books.update_job_progress.reset_mock()
    index.upsert.side_effect = None
    dependencies["chunks"].read_batch.side_effect = [[(2, "first")], [(8, "second")], []]
    await index_book("job", "book", **dependencies)

    books.update_job_progress.assert_awaited_once_with("job", stage=JobStage.INDEX, progress=99)
    index.reconcile.assert_awaited_once_with("book", [2, 8])
    books.finish_job.assert_awaited_once_with("job")


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_vectors", [False, True])
async def test_retry_after_last_upsert_verifies_then_repairs_if_needed(dependencies, missing_vectors):
    books = dependencies["books"]
    index = dependencies["index"]
    books.begin_job.return_value = SimpleNamespace(
        finished_at=None, stage=JobStage.INDEX, progress=99,
    )
    if missing_vectors:
        index.reconcile.side_effect = [VectorWriteError("missing keys"), None]

    await index_book("job", "book", **dependencies)

    assert dependencies["embedder"].embed.await_count == (2 if missing_vectors else 0)
    assert index.reconcile.await_count == (2 if missing_vectors else 1)
    books.update_job_progress.assert_not_awaited()
    books.finish_job.assert_awaited_once_with("job")
