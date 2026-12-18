import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pymilvus import MilvusException

from app.core.settings import RetrievalSettings
from app.infra.rerank.dashscope import RerankError
from app.modules.books.exceptions import BookNotFound, BookNotReady
from ai_read_harness.rag.ports import RerankHit, RerankInputTooLarge
from app.modules.reading import retrieval as hybrid
from app.bootstrap import retrieval as dependencies
from app.infra.retrieval.keyword import KeywordSearchError
from app.infra.retrieval.vector import ChunkIndexMismatch, RetrievedChunk


def chunk(order, *, book="book", score=1.0):
    return RetrievedChunk(book, order, score, f"原文 {order}", ("章节",), 1, 1, order, order + 1)


@pytest.fixture
def scope(monkeypatch):
    @asynccontextmanager
    async def sessions():
        yield object()

    require_ready = AsyncMock(return_value=SimpleNamespace(id="book"))
    read_version = AsyncMock(return_value=(datetime(2026, 12, 2), "job"))
    monkeypatch.setattr(hybrid.BookService, "require_ready", require_ready)
    monkeypatch.setattr(hybrid.BookRepository, "get_ready_index_version", read_version)
    return SimpleNamespace(sessions=sessions, authorize=require_ready, version=read_version)


def service(scope, *, vector=None, keyword=None, reranker=None, config=None):
    return hybrid.BookHybridRetriever(
        scope.sessions, storage=object(), queue=object(),
        vector=vector if vector is not None else AsyncMock(return_value=[chunk(2), chunk(1)]),
        keyword=keyword if keyword is not None else AsyncMock(return_value=[chunk(3), chunk(1)]),
        reranker=reranker, config=config or RetrievalSettings(
            RETRIEVAL_VECTOR_K=3, RETRIEVAL_KEYWORD_K=3, RETRIEVAL_FINAL_K=2,
            RETRIEVAL_RERANK_CANDIDATES=3,
        ),
    )


def test_rrf_uses_one_based_ranks_and_stable_ties():
    evidence = hybrid.fuse_rankings(
        "book", [chunk(3), chunk(3, score=2), chunk(5)],
        [chunk(2), chunk(5, score=42)], rrf_k=60,
    )
    assert [hit.chunk.ord for hit in evidence] == [5, 2, 3]
    assert evidence[0].vector_rank == evidence[0].keyword_rank == 2
    assert evidence[0].fusion_score == pytest.approx(2 / 62)
    assert evidence[1].fusion_score == pytest.approx(1 / 61)
    assert evidence[1].vector_rank is None
    assert not hybrid.fuse_rankings("book", [], [], rrf_k=60)


@pytest.mark.asyncio
async def test_recall_overlaps_and_rerank_maps_the_truncated_snapshot(scope):
    vector_started = asyncio.Event()
    keyword_started = asyncio.Event()

    async def vector(user_id, book_id, query, *, limit):
        assert (user_id, book_id, query, limit) == ("owner", "book", "句子", 3)
        vector_started.set()
        await keyword_started.wait()
        return [chunk(3), chunk(5), chunk(7)]

    async def keyword(user_id, book_id, query, *, limit):
        keyword_started.set()
        await vector_started.wait()
        return [chunk(2), chunk(5)]

    rerank = AsyncMock(return_value=[RerankHit(2, 0.8), RerankHit(1, 0.8)])
    result = await service(scope, vector=vector, keyword=keyword, reranker=SimpleNamespace(
        rerank=rerank
    )).retrieve(" owner ", "alias", " 句子 ")
    rerank.assert_awaited_once_with(
        query="句子", documents=["原文 5", "原文 2", "原文 3"], top_n=2
    )
    assert [hit.chunk.ord for hit in result.evidence] == [2, 3]
    assert [hit.rerank_score for hit in result.evidence] == [0.8, 0.8]
    assert result.index_version == scope.version.return_value
    assert result.rerank_status == "applied"
    assert scope.version.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    [], [RerankHit(0, 1)], [RerankHit(0, 1), RerankHit(0, 0.5)],
    [RerankHit(3, 1), RerankHit(0, 0.5)], [RerankHit(1, float("nan")), RerankHit(0, 0.5)],
    [RerankHit(1, float("inf")), RerankHit(0, 0.5)], RerankError("provider rejected"),
    TimeoutError(),
])
async def test_rerank_failure_preserves_rrf_and_evidence(scope, response):
    rerank = AsyncMock(side_effect=response) if isinstance(response, Exception) else AsyncMock(
        return_value=response
    )
    result = await service(scope, reranker=SimpleNamespace(rerank=rerank)).retrieve("owner", "book", "句")
    assert result.rerank_status == "degraded"
    assert [hit.chunk.ord for hit in result.evidence] == [1, 2]
    assert result.evidence[0].chunk.page_start == 1
    assert result.evidence[0].rerank_score is None


@pytest.mark.asyncio
async def test_rerank_guard_and_tiny_candidate_set_are_skipped(scope):
    rerank = AsyncMock(side_effect=RerankInputTooLarge())
    retriever = service(scope, reranker=SimpleNamespace(rerank=rerank))
    result = await retriever.retrieve("owner", "book", "句")
    assert (result.rerank_status, result.rerank_reason) == ("skipped", "input_budget")
    rerank.reset_mock()
    only_one = service(
        scope, vector=AsyncMock(return_value=[]), keyword=AsyncMock(return_value=[chunk(3)]),
        reranker=SimpleNamespace(rerank=rerank),
    )
    result = await only_one.retrieve("owner", "book", "句")
    assert result.rerank_reason == "insufficient_candidates"
    assert not result.failed_sources
    rerank.assert_not_called()


@pytest.mark.asyncio
async def test_empty_is_distinct_from_unavailable(scope):
    empty = AsyncMock(return_value=[])
    vector_failure = AsyncMock(side_effect=hybrid.VectorBackendUnavailable())
    keyword_failure = AsyncMock(side_effect=KeywordSearchError())
    rerank = AsyncMock()
    result = await service(scope, vector=empty, keyword=empty, reranker=SimpleNamespace(
        rerank=rerank
    )).retrieve("owner", "book", "句")
    assert result.evidence == result.failed_sources == ()
    rerank.assert_not_called()
    for vector, keyword in ((vector_failure, empty), (vector_failure, keyword_failure)):
        with pytest.raises(hybrid.HybridSearchUnavailable) as failure:
            await service(scope, vector=vector, keyword=keyword).retrieve("owner", "book", "句")
        assert "vector" in failure.value.details["failed_sources"]


@pytest.mark.asyncio
async def test_milvus_open_failure_preserves_keyword_branch(scope, monkeypatch):
    def fail_open(*args, **kwargs):
        raise MilvusException(message="offline")

    keyword = AsyncMock(return_value=[chunk(7), chunk(1)])
    monkeypatch.setattr(dependencies, "AsyncSessionFactory", scope.sessions)
    monkeypatch.setattr(dependencies, "MilvusClient", fail_open)
    monkeypatch.setattr(dependencies.settings, "embedding", SimpleNamespace(
        provider="dashscope", api_key="test",
    ))
    monkeypatch.setattr(dependencies, "get_book_keyword_retriever", lambda *args: SimpleNamespace(
        retrieve=keyword
    ))
    monkeypatch.setattr(dependencies, "build_reranker", lambda config: None)
    async with dependencies.open_book_hybrid_retriever(object(), object()) as retriever:
        result = await retriever.retrieve("owner", "book", "句")
    assert result.failed_sources == ("vector",)
    assert [item.chunk.ord for item in result.evidence] == [7, 1]


@pytest.mark.asyncio
async def test_recall_deadline_degrades_to_available_order(scope):
    async def stalled(*args, **kwargs):
        await asyncio.Future()

    retriever = service(scope, vector=stalled, keyword=AsyncMock(return_value=[chunk(9), chunk(1)]),
                        config=RetrievalSettings(RETRIEVAL_RECALL_TIMEOUT_SECONDS=0.01))
    result = await retriever.retrieve("owner", "book", "句")
    assert result.failed_sources == ("vector",)
    assert [hit.chunk.ord for hit in result.evidence] == [9, 1]


@pytest.mark.asyncio
async def test_cancelled_milvus_connection_is_closed(monkeypatch):
    started = asyncio.Event()
    release = Event()
    closed = Event()
    loop = asyncio.get_running_loop()

    def open_client(*args, **kwargs):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(2)
        return SimpleNamespace(close=closed.set)

    async def open_retriever():
        async with dependencies.open_book_vector_retriever(object(), object()):
            pytest.fail("Cancelled connection must not yield a retriever")

    monkeypatch.setattr(dependencies, "MilvusClient", open_client)
    monkeypatch.setattr(dependencies.settings, "embedding", SimpleNamespace(
        provider="dashscope", api_key="test",
    ))
    task = asyncio.create_task(open_retriever())
    try:
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        await asyncio.sleep(0)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed.is_set()


@pytest.mark.asyncio
async def test_caller_cancellation_drains_both_retrievers(scope):
    started = asyncio.Event()
    waiting = 0
    cleaned = 0

    async def stalled(*args, **kwargs):
        nonlocal waiting, cleaned
        waiting += 1
        if waiting == 2:
            started.set()
        try:
            await asyncio.Future()
        finally:
            cleaned += 1

    task = asyncio.create_task(service(scope, vector=stalled, keyword=stalled).retrieve(
        "owner", "book", "句"
    ))
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cleaned == 2


@pytest.mark.asyncio
async def test_authorization_and_unexpected_errors_are_not_degraded(scope):
    vector = AsyncMock(side_effect=RuntimeError("implementation fault"))
    scope.authorize.side_effect = BookNotFound()
    with pytest.raises(BookNotFound):
        await service(scope, vector=vector).retrieve("owner", "book", "句")
    vector.assert_not_called()
    scope.authorize.side_effect = None
    with pytest.raises(RuntimeError, match="implementation fault"):
        await service(scope, vector=vector).retrieve("owner", "book", "句")


@pytest.mark.asyncio
@pytest.mark.parametrize("during_rerank", [False, True])
async def test_reingest_invalidates_empty_or_reranked_candidates(scope, during_rerank):
    old = scope.version.return_value
    new = (old[0], "reingested")
    scope.version.side_effect = [old, old, new] if during_rerank else [old, new]
    rerank = AsyncMock(return_value=[RerankHit(0, 1), RerankHit(1, 0.5)])
    empty = None if during_rerank else AsyncMock(return_value=[])
    with pytest.raises(BookNotReady):
        await service(scope, vector=empty, keyword=empty, reranker=SimpleNamespace(
            rerank=rerank
        )).retrieve("owner", "book", "句")
    assert rerank.await_count == int(during_rerank)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_candidate", [
    chunk(1, book="different"), replace(chunk(1), text="原文变更"), replace(chunk(1), page_end=3),
])
async def test_inconsistent_candidates_never_reach_reranker(scope, bad_candidate):
    rerank = AsyncMock()
    with pytest.raises(ChunkIndexMismatch):
        await service(scope, keyword=AsyncMock(return_value=[bad_candidate]), reranker=SimpleNamespace(
            rerank=rerank
        )).retrieve("owner", "book", "句")
    rerank.assert_not_called()
