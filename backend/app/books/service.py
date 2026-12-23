import asyncio
from dataclasses import dataclass
from pathlib import Path
from .parsing import validate
from typing import Protocol
from .indexing import passage, SearchIndex
from .models import Book, BookVersion, InvalidBook, ReadingAnchor


class BookStore(Protocol):
    async def upload(self, user, filename, title, fmt, data) -> Book: ...
    async def get(self, user, book_id) -> Book: ...
    async def list_books(self, user) -> list[Book]: ...
    async def published_length(self, user, book_id, version_id) -> int: ...
    async def source(self, user, book_id) -> tuple[str, bytes, str]: ...
    async def document(
        self, user, book_id, version_id=None, *, search=False
    ) -> tuple[BookVersion, str, tuple | None]: ...
    async def stage(
        self, user, book_id, version_id, doc, index_id, recipe, chunks
    ) -> None: ...


@dataclass(frozen=True)
class Library:
    store: BookStore
    index: SearchIndex
    cloud: SearchIndex | None = None

    async def upload(self, user, filename, mime, data):
        fmt = await asyncio.to_thread(validate, filename, mime, data)
        title = Path(filename).stem.strip()[:200]
        if not title:
            raise InvalidBook()
        return await self.store.upload(user, filename, title, fmt, data)

    async def read(self, user, book_id, start, length, version_id=None):
        if not 1 <= length <= 8192:
            raise InvalidBook()
        version, body, _ = await self.store.document(user, book_id, version_id)
        return passage(version, body, start, min(start + length, len(body)))

    async def resolve(self, user, anchor: ReadingAnchor):
        version, body, _ = await self.store.document(
            user, anchor.book_id, anchor.version_id
        )
        return passage(version, body, anchor.start, anchor.end)

    async def search(self, user, book_id, query, limit=5, version_id=None):
        version, body, index = await self.store.document(
            user, book_id, version_id, search=True
        )
        engine = self.cloud if self.cloud and self.cloud.accepts(index[1]) else self.index
        return await engine.search(version, body, index, query, limit)
