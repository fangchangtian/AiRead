import asyncio
import os
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import insert, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.modules.books.exceptions import BookNotFound, BookNotReady
from app.modules.books.models import Book, BookChunk
from app.modules.books.repository import BookChunkRepository, BookRepository
from ai_read_harness.rag.chunking.models import Chunk
from app.infra.retrieval.keyword import BookKeywordRetriever, KeywordSearchError


def make_retriever(sessions, *, backend="pg_trgm", timeout=2):
    return BookKeywordRetriever(
        sessions, storage=Mock(), queue=Mock(), backend=backend,
        default_limit=20, timeout_seconds=timeout,
    )


@pytest.mark.asyncio
async def test_keyword_query_routes_and_distinguishes_empty_from_timeout(monkeypatch):
    @asynccontextmanager
    async def sessions():
        yield object()

    book = Book(
        id="target", user_id="owner", status="ready", title="Test",
        file_name="test.pdf", file_size=1, file_mime="application/pdf",
    )
    monkeypatch.setattr(BookRepository, "get", AsyncMock(return_value=book))
    search = AsyncMock(return_value=[])
    monkeypatch.setattr(BookChunkRepository, "search_keywords", search)
    retriever = make_retriever(sessions, timeout=0.05)

    assert await retriever.retrieve("owner", "target", " 道 ") == []
    search.assert_awaited_with("target", "owner", "道", limit=20, use_trigram=False)
    assert await retriever.retrieve("owner", "target", "道可道") == []
    search.assert_awaited_with("target", "owner", "道可道", limit=20, use_trigram=True)
    assert await retriever.retrieve("owner", "target", "无 为") == []
    search.assert_awaited_with("target", "owner", "无 为", limit=20, use_trigram=False)

    for query, limit in [("", 2), ("？！", 2), ("道\x00", 2), ("道" * 257, 2), ("道", 101)]:
        with pytest.raises(ValueError):
            await retriever.retrieve("owner", "target", query, limit=limit)

    search.return_value = None
    with pytest.raises(BookNotReady):
        await retriever.retrieve("owner", "target", "道")

    async def slow_search(*args, **kwargs):
        await asyncio.sleep(1)

    search.side_effect = slow_search
    with pytest.raises(KeywordSearchError):
        await retriever.retrieve("owner", "target", "道")


@pytest.mark.asyncio
async def test_postgres_keyword_ranking_isolation_and_chunk_replacement():
    url = os.environ.get("TEST_KEYWORD_POSTGRES_URL")
    if not url:
        pytest.skip("set TEST_KEYWORD_POSTGRES_URL to a writable PostgreSQL test database")

    engine = create_async_engine(url)
    schema = f"keyword_test_{uuid4().hex}"
    try:
        async with engine.connect() as conn, conn.begin():
            await conn.execute(text(f"CREATE SCHEMA {schema}"))
            await conn.execute(text(f"SET LOCAL search_path TO {schema}, public"))
            await conn.run_sync(Book.__table__.create)
            await conn.run_sync(BookChunk.__table__.create)

            await conn.execute(insert(Book), [
                dict(id=book, user_id=owner, status=status, title=book, file_name="test.txt",
                     file_size=1, file_sha256="a" * 64, file_mime="text/plain")
                for book, owner, status in [
                    ("target", "owner", "ready"), ("other", "owner", "ready"),
                    ("private", "reader", "ready"), ("importing", "owner", "parsing"),
                ]
            ])
            await conn.execute(insert(BookChunk), [
                dict(book_id=book, ord=order, text=body, heading_path=["第一章"],
                     page_start=2, page_end=2, char_start=0, char_end=len(body),
                     page_spans=[], strategy_version="test")
                for book, order, body in [
                    ("target", 0, "庄子讲无为"),
                    ("target", 1, "百分号%_!检索"),
                    ("target", 2, "百分号XX!检索"),
                    ("target", 4, "庄子"),
                    ("other", 0, "庄子"),
                    ("private", 0, "庄子"),
                    ("importing", 0, "庄子"),
                ]
            ])

            sessions = async_sessionmaker(conn, join_transaction_mode="rollback_only")
            retriever = make_retriever(sessions)
            for backend in ("pg_trgm", "literal"):
                searcher = make_retriever(sessions, backend=backend)
                ranked = await searcher.retrieve("owner", "target", "庄子")
                assert [(hit.ord, hit.score) for hit in ranked] == [(4, 2.0), (0, 1.0)]
                assert ranked[0].heading_path == ("第一章",)
                assert ranked[0].page_start == 2
                assert (await searcher.retrieve("owner", "target", "庄", limit=1))[0].ord == 0
                assert (await searcher.retrieve("owner", "target", "庄子讲无为"))[0].ord == 0
                assert [hit.ord for hit in await searcher.retrieve("owner", "target", "百分号%_!")] == [1]
                assert await searcher.retrieve("owner", "target", "孟子") == []

            with pytest.raises(BookNotFound):
                await retriever.retrieve("owner", "private", "庄子")
            with pytest.raises(BookNotReady):
                await retriever.retrieve("owner", "importing", "庄子")

            new_chunk = Chunk(0, "孟子讲仁政", ("第二章",), 3, 3, 0, 5, (), "test")
            async with conn.begin_nested() as replacement:
                async with sessions() as session:
                    await BookChunkRepository(session).replace("target", [new_chunk])
                await replacement.rollback()
            assert await retriever.retrieve("owner", "target", "庄子")

            await conn.execute(update(Book).where(Book.id == "target").values(status="parsing"))
            async with sessions() as session:
                await BookChunkRepository(session).replace("target", [new_chunk])
            with pytest.raises(BookNotReady):
                await retriever.retrieve("owner", "target", "仁政")
            await conn.execute(update(Book).where(Book.id == "target").values(status="ready"))
            assert await retriever.retrieve("owner", "target", "庄子") == []
            assert [hit.text for hit in await retriever.retrieve("owner", "target", "仁政")] == [
                new_chunk.text
            ]
            await conn.rollback()
    finally:
        await engine.dispose()
