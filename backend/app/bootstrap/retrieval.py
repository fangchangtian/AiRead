"""Build the PostgreSQL and Milvus search adapters."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from pymilvus import MilvusClient, MilvusException
from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeoutError

from app.core.settings import RerankSettings, settings
from app.core.exceptions import DependencyUnavailable
from app.infra.database.session import AsyncSessionFactory
from app.infra.embedding.dashscope import DashScopeEmbedder, EmbeddingError
from app.infra.rerank.factory import build_reranker
from app.infra.vector.milvus import MilvusChunkSearch, VectorSearchError
from app.modules.books.ports import IngestQueue, ObjectStorage
from ai_read_harness.rag.ports import MAX_VECTOR_CANDIDATES
from app.modules.reading.retrieval import BookHybridRetriever, VectorBackendUnavailable
from app.infra.retrieval.keyword import MAX_KEYWORD_CANDIDATES, BookKeywordRetriever
from app.infra.retrieval.vector import BookVectorRetriever, ChunkIndexMismatch, RetrievedChunk


def get_book_keyword_retriever(
    storage: ObjectStorage,
    queue: IngestQueue,
) -> BookKeywordRetriever:
    retrieval = settings.retrieval
    try:
        return BookKeywordRetriever(
            AsyncSessionFactory,
            storage=storage,
            queue=queue,
            backend=retrieval.keyword_backend.strip().lower(),
            default_limit=min(retrieval.keyword_k, MAX_KEYWORD_CANDIDATES),
            timeout_seconds=retrieval.keyword_timeout_seconds,
        )
    except ValueError as error:
        raise DependencyUnavailable(str(error)) from error


@asynccontextmanager
async def open_book_vector_retriever(
    storage: ObjectStorage,
    queue: IngestQueue,
    *,
    connect_timeout: float = 10,
    search_timeout: float = 10,
) -> AsyncIterator[BookVectorRetriever]:
    embedding = settings.embedding
    if embedding.provider.strip().lower() != "dashscope" or not embedding.api_key.strip():
        raise VectorBackendUnavailable("书籍检索所需的 DashScope Embedding 尚未配置")

    vector = settings.vector
    opening = asyncio.create_task(asyncio.to_thread(
        MilvusClient, uri=vector.uri, token=vector.token, db_name=vector.db_name, timeout=connect_timeout
    ))
    try:
        client = await asyncio.shield(opening)
    except asyncio.CancelledError:
        # A cancelled thread await can still finish opening a live connection.
        (opened,) = await asyncio.gather(opening, return_exceptions=True)
        if not isinstance(opened, BaseException):
            await asyncio.to_thread(opened.close)
        raise
    except (MilvusException, OSError) as error:
        raise VectorBackendUnavailable("无法连接书籍向量索引") from error

    try:
        async with httpx.AsyncClient() as http:
            yield BookVectorRetriever(
                AsyncSessionFactory,
                storage=storage,
                queue=queue,
                embedder=DashScopeEmbedder(http, embedding),
                index=MilvusChunkSearch(client, vector, timeout=search_timeout),
                default_limit=min(settings.retrieval.vector_k, MAX_VECTOR_CANDIDATES),
            )
    finally:
        await asyncio.to_thread(client.close)


@asynccontextmanager
async def open_book_hybrid_retriever(
    storage: ObjectStorage,
    queue: IngestQueue,
    *,
    rerank_settings: RerankSettings | None = None,
) -> AsyncIterator[BookHybridRetriever]:
    config = settings.retrieval
    requested_rerank = rerank_settings or settings.rerank
    rerank_config = requested_rerank.model_copy(update={
        "timeout_seconds": min(requested_rerank.timeout_seconds, config.rerank_budget_seconds)
    })
    keyword = get_book_keyword_retriever(storage, queue)

    async def vector(
        user_id: str, book_id: str, query: str, *, limit: int
    ) -> list[RetrievedChunk]:
        try:
            async with open_book_vector_retriever(
                storage, queue,
                connect_timeout=config.recall_timeout_seconds / 3,
                search_timeout=config.recall_timeout_seconds / 2,
            ) as retriever:
                return await retriever.retrieve(user_id, book_id, query, limit=limit)
        except VectorSearchError as error:
            raise ChunkIndexMismatch() from error
        except (EmbeddingError, MilvusException, DBAPIError, PoolTimeoutError, OSError) as error:
            raise VectorBackendUnavailable() from error

    reranker = build_reranker(rerank_config)
    try:
        yield BookHybridRetriever(
            AsyncSessionFactory, storage=storage, queue=queue, vector=vector,
            keyword=keyword.retrieve, reranker=reranker, config=config,
        )
    finally:
        if reranker is not None:
            await reranker.aclose()
