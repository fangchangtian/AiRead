"""Retrieve original passages from one authorized, indexed book."""

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.exceptions import DependencyUnavailable
from app.modules.books.exceptions import BookNotReady
from app.modules.books.ports import IngestQueue, ObjectStorage
from app.modules.books.repository import BookChunkRepository, BookRepository
from app.modules.books.service import BookService
from ai_read_harness.rag.ports import MAX_VECTOR_CANDIDATES, ChunkVectorSearch, Embedder
from ai_read_harness.rag.types import RetrievedChunk


class ChunkIndexMismatch(DependencyUnavailable):
    code = "CHUNK_INDEX_MISMATCH"
    message = "书籍向量索引与原文切片不一致"


class BookVectorRetriever:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        storage: ObjectStorage,
        queue: IngestQueue,
        embedder: Embedder,
        index: ChunkVectorSearch,
        default_limit: int,
    ) -> None:
        self._sessions = sessions
        self._storage = storage
        self._queue = queue
        self._embedder = embedder
        self._index = index
        self._default_limit = default_limit

    async def retrieve(
        self, user_id: str, book_id: str, query: str, *, limit: int | None = None
    ) -> list[RetrievedChunk]:
        query = query.strip()
        if not query:
            raise ValueError("query must not be empty")
        if limit is None:
            limit = self._default_limit
        if type(limit) is not int or not 1 <= limit <= MAX_VECTOR_CANDIDATES:
            raise ValueError(f"limit must be between 1 and {MAX_VECTOR_CANDIDATES}")
        user_id = (user_id or "").strip()

        async with self._sessions() as session:
            books = BookService(session, storage=self._storage, queue=self._queue)
            book = await books.require_ready(user_id, book_id)
            book_id = book.id
            version = await BookRepository(session).get_ready_index_version(book_id, user_id)
            if version is None:
                raise BookNotReady()

        # Release the database connection before making external calls.
        (vector,) = await self._embedder.embed([query])
        hits = await self._index.search(book_id, vector, limit=limit)
        orders = [hit.ord for hit in hits]
        async with self._sessions() as session:
            chunks = (
                await BookChunkRepository(session).get_by_orders(book_id, orders) if orders else []
            )
            # Read after the chunks so re-ingest cannot replace them between
            # the freshness check and hydration. Check empty results too.
            current_version = await BookRepository(session).get_ready_index_version(
                book_id, user_id
            )
            if current_version != version:
                raise BookNotReady("书籍索引已变更，请重新检索")

            by_order = {chunk.ord: chunk for chunk in chunks}
            if len(orders) != len(by_order) or by_order.keys() != set(orders):
                raise ChunkIndexMismatch()
            return [
                RetrievedChunk(
                    book_id=book_id,
                    ord=hit.ord,
                    score=hit.score,
                    text=by_order[hit.ord].text,
                    heading_path=tuple(by_order[hit.ord].heading_path),
                    page_start=by_order[hit.ord].page_start,
                    page_end=by_order[hit.ord].page_end,
                    char_start=by_order[hit.ord].char_start,
                    char_end=by_order[hit.ord].char_end,
                )
                for hit in hits
            ]
