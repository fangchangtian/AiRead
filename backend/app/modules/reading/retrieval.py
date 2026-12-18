import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Protocol

from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ai_read_harness.rag.ports import Reranker
from ai_read_harness.rag.retrieval.fusion import InconsistentCandidates, fuse_rankings as fuse_candidates
from ai_read_harness.rag.retrieval.pipeline import (
    HybridOptions,
    HybridPipeline,
    HybridRecallUnavailable,
    RecallUnavailable,
)
from ai_read_harness.rag.types import RankedEvidence, RerankStatus, RetrievedChunk
from app.core.settings import RetrievalSettings
from app.core.exceptions import DependencyUnavailable
from app.infra.retrieval.keyword import normalize_query
from app.infra.retrieval.vector import ChunkIndexMismatch
from app.modules.books.exceptions import BookNotReady
from app.modules.books.ports import IngestQueue, ObjectStorage
from app.modules.books.repository import BookRepository
from app.modules.books.service import BookService

IndexVersion = tuple[datetime, str | None]


class VectorBackendUnavailable(DependencyUnavailable, RecallUnavailable):
    code = "VECTOR_BACKEND_UNAVAILABLE"
    message = "书籍向量检索暂时不可用"


class HybridSearchUnavailable(DependencyUnavailable):
    code = "HYBRID_SEARCH_UNAVAILABLE"
    message = "书籍混合检索暂时不可用"


class ChunkRetriever(Protocol):
    async def __call__(
        self, user_id: str, book_id: str, query: str, *, limit: int
    ) -> list[RetrievedChunk]: ...


@dataclass(frozen=True, slots=True)
class HybridSearchResult:
    book_id: str
    index_version: IndexVersion
    evidence: tuple[RankedEvidence, ...]
    failed_sources: tuple[str, ...]
    rerank_status: RerankStatus
    rerank_reason: str | None


def fuse_rankings(
    book_id: str,
    vector: Sequence[RetrievedChunk],
    keyword: Sequence[RetrievedChunk],
    *,
    rrf_k: int,
) -> list[RankedEvidence]:
    try:
        return fuse_candidates(book_id, vector, keyword, rrf_k=rrf_k)
    except InconsistentCandidates:
        raise ChunkIndexMismatch() from None


class BookHybridRetriever:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        storage: ObjectStorage,
        queue: IngestQueue,
        vector: ChunkRetriever,
        keyword: ChunkRetriever,
        reranker: Reranker | None,
        config: RetrievalSettings,
    ) -> None:
        self._sessions = sessions
        self._storage = storage
        self._queue = queue
        self._vector = vector
        self._keyword = keyword
        self._config = config
        self._pipeline = HybridPipeline(
            HybridOptions(
                vector_k=config.vector_k,
                keyword_k=config.keyword_k,
                rrf_k=config.rrf_k,
                rerank_candidates=config.rerank_candidates,
                final_k=config.final_k,
                recall_timeout_seconds=config.recall_timeout_seconds,
                rerank_budget_seconds=config.rerank_budget_seconds,
            ),
            reranker,
        )

    async def _book_version(self, user_id: str, book_id: str) -> tuple[str, IndexVersion]:
        try:
            async with asyncio.timeout(self._config.keyword_timeout_seconds), self._sessions() as session:
                books = BookService(session, storage=self._storage, queue=self._queue)
                book = await books.require_ready(user_id, book_id)
                version = await BookRepository(session).get_ready_index_version(book.id, user_id)
                if version is None:
                    raise BookNotReady()
                return book.id, version
        except (DBAPIError, PoolTimeoutError, TimeoutError, OSError):
            raise HybridSearchUnavailable("无法校验书籍索引版本") from None

    async def retrieve(self, user_id: str, book_id: str, query: str) -> HybridSearchResult:
        query = normalize_query(query)
        user_id = (user_id or "").strip()
        book_id, version = await self._book_version(user_id, book_id)

        async def validate_snapshot() -> None:
            if (await self._book_version(user_id, book_id))[1] != version:
                raise BookNotReady("书籍索引已变更，请重新检索")

        try:
            result = await self._pipeline.retrieve(
                book_id,
                query,
                vector=partial(self._vector, user_id, book_id),
                keyword=partial(self._keyword, user_id, book_id),
                validate_snapshot=validate_snapshot,
            )
        except HybridRecallUnavailable as error:
            raise HybridSearchUnavailable(details={"failed_sources": list(error.failed_sources)}) from None
        except InconsistentCandidates:
            raise ChunkIndexMismatch() from None
        return HybridSearchResult(
            book_id, version, result.evidence, result.failed_sources,
            result.rerank_status, result.rerank_reason,
        )
