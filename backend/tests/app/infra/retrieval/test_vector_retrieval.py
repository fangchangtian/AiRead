from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.core.settings import VectorSettings
from app.infra.vector.milvus import MilvusChunkSearch, VectorSearchError, chunk_id
from app.modules.books.exceptions import BookNotFound, BookNotReady
from app.modules.books.models import Book, BookChunk
from app.modules.books.repository import BookChunkRepository, BookRepository
from ai_read_harness.rag.ports import VectorHit
from app.infra.retrieval.vector import BookVectorRetriever, ChunkIndexMismatch


@pytest.fixture
def retrieval(monkeypatch):
    @asynccontextmanager
    async def sessions():
        yield object()

    now = datetime.now(timezone.utc)
    book = Book(
        id="target", user_id="owner", status="ready", title="Test",
        file_name="test.pdf", file_size=1, file_mime="application/pdf",
    )
    monkeypatch.setattr(BookRepository, "get", AsyncMock(return_value=book))
    version = AsyncMock(return_value=(now, "job-1"))
    monkeypatch.setattr(BookRepository, "get_ready_index_version", version)
    chunks = AsyncMock(return_value=[
        BookChunk(
            book_id="target", ord=order, text=f"原文 {order}", heading_path=["第一章"],
            page_start=1, page_end=2, char_start=0, char_end=5,
        )
        for order in (1, 7)
    ])
    monkeypatch.setattr(BookChunkRepository, "get_by_orders", chunks)
    embedder = SimpleNamespace(embed=AsyncMock(return_value=[[1.0, 0.0]]))
    index = SimpleNamespace(search=AsyncMock(return_value=[VectorHit(7, 0.9), VectorHit(1, 0.7)]))
    retriever = BookVectorRetriever(
        sessions, storage=Mock(), queue=Mock(), embedder=embedder, index=index, default_limit=20
    )
    return SimpleNamespace(
        book=book, version=version, chunks=chunks, embedder=embedder, index=index,
        retriever=retriever,
    )


@pytest.mark.asyncio
async def test_retrieval_hydrates_in_vector_rank_order(retrieval):
    results = await retrieval.retriever.retrieve("owner", "target", "  原文  ")
    retrieval.embedder.embed.assert_awaited_once_with(["原文"])
    retrieval.index.search.assert_awaited_once_with("target", [1.0, 0.0], limit=20)
    retrieval.chunks.assert_awaited_once_with("target", [7, 1])
    assert [(item.ord, item.score, item.text) for item in results] == [
        (7, 0.9, "原文 7"), (1, 0.7, "原文 1")
    ]
    assert results[0].heading_path == ("第一章",)
    assert (results[0].page_start, results[0].page_end) == (1, 2)
    assert (results[0].char_start, results[0].char_end) == (0, 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("user,status,error", [
    ("other", "ready", BookNotFound), ("owner", "parsing", BookNotReady),
])
async def test_checks_book_access_before_embedding(retrieval, user, status, error):
    retrieval.book.status = status
    with pytest.raises(error):
        await retrieval.retriever.retrieve(user, "target", "原文")
    retrieval.embedder.embed.assert_not_awaited()
    retrieval.index.search.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("query,limit", [(" ", 2), ("原文", 0), ("原文", 101)])
async def test_rejects_invalid_search_input(retrieval, query, limit):
    with pytest.raises(ValueError):
        await retrieval.retriever.retrieve("owner", "target", query, limit=limit)
    retrieval.embedder.embed.assert_not_awaited()


@pytest.mark.asyncio
async def test_empty_result_is_distinct_from_search_timeout(retrieval):
    retrieval.index.search.return_value = []
    assert await retrieval.retriever.retrieve("owner", "target", "原文") == []
    retrieval.chunks.assert_not_awaited()
    retrieval.index.search.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        await retrieval.retriever.retrieve("owner", "target", "原文")


@pytest.mark.asyncio
async def test_rejects_missing_chunks_and_changed_index(retrieval):
    retrieval.chunks.return_value = []
    with pytest.raises(ChunkIndexMismatch):
        await retrieval.retriever.retrieve("owner", "target", "原文")

    stamp, job = retrieval.version.return_value
    retrieval.chunks.return_value = [BookChunk(book_id="target", ord=1, text="重导后的正文")]
    retrieval.index.search.return_value = [VectorHit(1, 0.9)]
    retrieval.version.side_effect = [(stamp, job), (stamp, "job-2")]
    with pytest.raises(BookNotReady, match="索引已变更"):
        await retrieval.retriever.retrieve("owner", "target", "原文")


@pytest.mark.asyncio
async def test_milvus_search_filters_and_checks_hit_identity():
    client = Mock()
    hit = {"id": chunk_id("target", 7), "entity": {"book_id": "target", "ord": 7}, "distance": 0.8}
    client.search.return_value = [[hit]]
    config = VectorSettings().model_copy(update={"metric_type": "L2"})
    search = MilvusChunkSearch(client, config)
    assert await search.search("target", [1.0], limit=3) == [VectorHit(7, 0.8)]
    assert client.search.call_args.kwargs == {
        "collection_name": config.chunk_collection, "data": [[1.0]], "anns_field": "embedding",
        "filter": 'book_id == "target"', "limit": 3, "search_params": {"metric_type": "L2"},
        "output_fields": ["book_id", "ord"], "consistency_level": "Strong", "timeout": 10,
    }

    hit["entity"]["book_id"] = "other"
    with pytest.raises(VectorSearchError):
        await search.search("target", [1.0], limit=3)
