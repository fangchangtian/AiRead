"""Single-book exact search. Persist offsets and vectors, never duplicate chunk text."""

import asyncio
import json
import math
import re
import zlib
from bisect import bisect_right
from app.shared.local_search import features
from dataclasses import dataclass
from hashlib import sha256

from ai_read_harness.rag.ports import Embedder
from ai_read_harness.rag.parsing.source import source_windows
from ai_read_harness.rag.chunking.chunker import chunk_document, chunk_structure
from ai_read_harness.rag.chunking.options import ChunkingOptions
from ai_read_harness.rag.types import RetrievedChunk
from ai_read_harness.rag.retrieval.fusion import fuse_rankings
from .models import ReadingAnchor, Passage, Hit, InvalidBook, NotReady


def passage(version, body, start, end):
    if not 0 <= start <= end <= len(body):
        raise InvalidBook()
    stack = []
    for chapter in version.chapters:
        if chapter.start <= start:
            while stack and stack[-1].level >= chapter.level:
                stack.pop()
            stack.append(chapter)
    return Passage(
        anchor=ReadingAnchor(
            book_id=version.book_id, version_id=version.version_id, start=start, end=end
        ),
        text=body[start:end],
        page=bisect_right(version.pages, start) or None,
        headings=[item.title for item in stack],
    )


def _features(text):
    return dict(features(text))


def _norm(vector):
    norm = math.sqrt(sum(v * v for v in vector.values()))
    if not math.isfinite(norm) or not norm:
        raise ValueError("Invalid embedding")
    return norm


def _encode(rows):
    return zlib.compress(
        json.dumps(
            rows, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode(),
        1,
    )


def _rows(blob):
    # Decode one embedding batch at a time, even on a long book.
    offset = 0
    while offset < len(blob):
        size = int.from_bytes(blob[offset : offset + 4], "big")
        offset += 4
        yield from json.loads(zlib.decompress(blob[offset : offset + size]))
        offset += size


@dataclass(frozen=True)
class SearchIndex:
    size: int = 900
    embedder: Embedder | None = None
    model: str = "local-char-1-2"

    def __post_init__(self):
        if (
            not 256 <= self.size <= 4096
            or not self.model.strip()
            or (self.embedder is None) != (self.model == "local-char-1-2")
        ):
            raise ValueError("Invalid index configuration")

    @property
    def recipe(self):
        return f"source-paragraph-v3/{self.size}/{self.model}"

    def accepts(self, recipe):
        return recipe in (
            self.recipe,
            f"source-paragraph-v2/{self.size}/{self.model}",
            f"source-structural-v2/{self.size}/{self.model}",
            f"paragraph-batched-v1/{self.size}/{self.model}",
        )

    @property
    def options(self):
        return ChunkingOptions(
            strategy="paragraph-v2",
            max_chars=self.size,
            target_chars=self.size * 3 // 4,
            min_chars=self.size // 3,
        )

    async def spans(self, body, context, pages, levels):
        windows = source_windows(body, levels=levels, pages=pages)
        while True:
            await context.ensure_active()
            window = await asyncio.to_thread(next, windows, None)
            if window is None:
                break
            offset, doc = window
            if self.embedder is None:
                chunks = await asyncio.to_thread(chunk_structure, doc, self.options)
            else:
                chunks = await chunk_document(doc, self.options, embedder=self.embedder)
            for chunk in chunks:
                yield offset + chunk.char_start, offset + chunk.char_end

    async def vectors(self, texts):
        if self.embedder is None:
            return await asyncio.to_thread(lambda: [_features(text) for text in texts])
        values = await self.embedder.embed(texts)
        if len(values) != len(texts):
            raise ValueError("Missing embeddings")
        return [{str(i): float(v) for i, v in enumerate(row)} for row in values]

    async def build(self, body, context, *, pages=None, levels=None):
        encoded = bytearray()
        dimension = None
        spans = self.spans(body, context, pages or [], levels or {})
        while True:
            batch = []
            async for span in spans:
                batch.append(span)
                if len(batch) == 32:
                    break
            if not batch:
                break
            await context.ensure_active()
            rows = []
            vectors = await self.vectors([body[a:b] for a, b in batch])
            for (a, b), vector in zip(batch, vectors, strict=True):
                if self.embedder is not None:
                    dimension = dimension or len(vector)
                    if len(vector) != dimension:
                        raise ValueError("Inconsistent embeddings")
                rows.append((a, b, vector, _norm(vector)))
            block = await asyncio.to_thread(_encode, rows)
            encoded.extend(len(block).to_bytes(4, "big"))
            encoded.extend(block)
        if not encoded:
            raise InvalidBook()
        return bytes(encoded)

    async def search(self, version, body, index, query, limit):
        index_id, recipe, blob = index
        if not self.accepts(recipe):
            raise NotReady("索引配置已变更，请重新入库")
        if not query.strip() or len(query) > 256 or not 1 <= limit <= 20:
            raise InvalidBook()
        [vector] = await self.vectors([query])
        return await asyncio.to_thread(
            self._rank, version, body, index_id, recipe, blob, vector, query, limit
        )

    def _rank(self, version, body, index_id, recipe, blob, q, query, limit):
        if (
            sha256(version.version_id.encode() + recipe.encode() + blob).hexdigest()
            != index_id
        ):
            raise NotReady()
        return self._rank_rows(version, body, index_id, q, query, limit, _rows(blob))

    def search_range(self, version, body, start, end, query, limit):
        """Rechunk only authorized text, avoiding even boundary-dependent ranking."""
        if (
            self.embedder is not None
            or not 0 <= start <= end <= len(body)
            or not query.strip()
        ):
            raise InvalidBook()
        visible = body[start:end]

        def local_rows():
            levels = {
                c.start: c.level for c in version.chapters if start <= c.start < end
            }
            for base, doc in source_windows(
                visible, levels=levels, pages=version.pages, offset=start
            ):
                for chunk in chunk_structure(doc, self.options):
                    v = _features(chunk.text)
                    yield (
                        start + base + chunk.char_start,
                        start + base + chunk.char_end,
                        v,
                        _norm(v),
                    )

        return self._rank_rows(
            version, body, "local-range", _features(query), query, limit, local_rows()
        )

    def _rank_rows(self, version, body, index_id, q, query, limit, rows):
        norm = _norm(q)
        terms = set(re.findall(r"\w+", query.casefold()))
        keyword = []
        vector = []
        spans = []
        for i, (a, b, v, n) in enumerate(rows):
            spans.append((a, b))
            if self.embedder is not None and len(v) != len(q):
                raise NotReady()
            score = sum(value * v.get(term, 0) for term, value in q.items()) / (
                norm * n
            )
            if score > 0:
                vector.append((score, i))
            text = body[a:b].casefold()
            matches = sum(text.count(term) for term in terms)
            if matches:
                keyword.append((matches, i))

        def candidates(scores):
            for score, i in sorted(scores, key=lambda pair: (-pair[0], pair[1]))[
                : limit * 3
            ]:
                a, b = spans[i]
                yield RetrievedChunk(
                    version.book_id, i, score, body[a:b], (), None, None, a, b
                )

        ranked = fuse_rankings(
            version.book_id,
            list(candidates(vector)),
            list(candidates(keyword)),
            rrf_k=60,
        )
        return [
            Hit(
                **passage(
                    version, body, r.chunk.char_start, r.chunk.char_end
                ).model_dump(),
                index_id=index_id,
                keyword_rank=r.keyword_rank,
                vector_rank=r.vector_rank,
            )
            for r in ranked[:limit]
        ]
