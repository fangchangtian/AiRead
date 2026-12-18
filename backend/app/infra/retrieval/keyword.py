"""Literal keyword retrieval from one authorized, ready book."""

import asyncio
from time import perf_counter

from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.exceptions import DependencyUnavailable
from app.core.logging import get_logger
from app.modules.books.exceptions import BookNotReady
from app.modules.books.ports import IngestQueue, ObjectStorage
from app.modules.books.repository import BookChunkRepository
from app.modules.books.service import BookService
from ai_read_harness.rag.types import RetrievedChunk
from ai_read_harness.rag.retrieval.pipeline import RecallUnavailable

logger = get_logger(__name__)

MAX_KEYWORD_CANDIDATES = 100
MAX_KEYWORD_QUERY_LENGTH = 256


class KeywordSearchError(DependencyUnavailable, RecallUnavailable):
    code = "KEYWORD_SEARCH_FAILED"
    message = "书籍关键词检索暂时不可用"


def normalize_query(query: str) -> str:
    query = query.strip()
    if (
        len(query) > MAX_KEYWORD_QUERY_LENGTH
        or "\x00" in query
        or not any(char.isalnum() for char in query)
    ):
        raise ValueError("query must contain letters or digits and be at most 256 characters")
    return query


class BookKeywordRetriever:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        storage: ObjectStorage,
        queue: IngestQueue,
        backend: str,
        default_limit: int,
        timeout_seconds: float,
    ) -> None:
        if backend not in {"pg_trgm", "literal"}:
            raise ValueError("RETRIEVAL_KEYWORD_BACKEND must be pg_trgm or literal")
        self._sessions = sessions
        self._storage = storage
        self._queue = queue
        self._backend = backend
        self._default_limit = default_limit
        self._timeout_seconds = timeout_seconds

    async def retrieve(
        self, user_id: str, book_id: str, query: str, *, limit: int | None = None
    ) -> list[RetrievedChunk]:
        query = normalize_query(query)
        if limit is None:
            limit = self._default_limit
        if type(limit) is not int or not 1 <= limit <= MAX_KEYWORD_CANDIDATES:
            raise ValueError(f"limit must be between 1 and {MAX_KEYWORD_CANDIDATES}")

        user_id = user_id.strip()
        # Punctuation and spaces break runs that can yield searchable trigrams.
        use_trigram = self._backend == "pg_trgm" and any(
            a.isalnum() and b.isalnum() and c.isalnum()
            for a, b, c in zip(query, query[1:], query[2:])
        )
        path = "pg_trgm" if use_trigram else "literal"
        started = perf_counter()
        try:
            async with asyncio.timeout(self._timeout_seconds), self._sessions() as session:
                books = BookService(session, storage=self._storage, queue=self._queue)
                book = await books.require_ready(user_id, book_id)
                hits = await BookChunkRepository(session).search_keywords(
                    book.id, user_id, query, limit=limit, use_trigram=use_trigram
                )
                if hits is None:
                    # Reuse domain semantics if the book was deleted or changed state.
                    await books.require_ready(user_id, book.id)
                    raise BookNotReady("书籍状态已变更，请重新检索")
                results = [
                    RetrievedChunk(
                        book_id=chunk.book_id,
                        ord=chunk.ord,
                        score=score,
                        text=chunk.text,
                        heading_path=tuple(chunk.heading_path),
                        page_start=chunk.page_start,
                        page_end=chunk.page_end,
                        char_start=chunk.char_start,
                        char_end=chunk.char_end,
                    )
                    for chunk, score in hits
                ]
        except (DBAPIError, PoolTimeoutError, TimeoutError, OSError) as error:
            logger.warning(
                "keyword_search_failed", path=path, error_type=type(error).__name__,
                elapsed_ms=round((perf_counter() - started) * 1000, 1),
            )
            raise KeywordSearchError() from None

        logger.debug(
            "keyword_search_completed", path=path, candidates=len(results),
            elapsed_ms=round((perf_counter() - started) * 1000, 1),
        )
        return results
