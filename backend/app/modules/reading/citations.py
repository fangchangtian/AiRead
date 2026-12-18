from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, HttpUrl

from ai_read_harness.rag.types import RerankStatus
from app.modules.reading.retrieval import HybridSearchResult, IndexVersion
from app.infra.retrieval.vector import ChunkIndexMismatch


class Citation(BaseModel):
    model_config = ConfigDict(frozen=True)

    source: Literal["book"] = Field(default="book", exclude_if=lambda value: value == "book")
    citation_id: str
    book_id: str
    index_version: IndexVersion | None = None
    ord: int
    text: str
    heading_path: tuple[str, ...]
    page_start: int | None
    page_end: int | None
    char_start: int
    char_end: int


class WebCitation(BaseModel):
    model_config = ConfigDict(frozen=True)

    source: Literal["web"]
    citation_id: str
    title: str
    url: HttpUrl
    text: str


ReadingCitation = Citation | WebCitation


@dataclass(frozen=True)
class EvidenceTable:
    id: UUID
    entries: tuple[ReadingCitation, ...]
    failed_sources: tuple[str, ...] = ()
    rerank_status: RerankStatus | None = None

    @classmethod
    def from_result(cls, result: HybridSearchResult, book_id: str) -> "EvidenceTable":
        if result.book_id != book_id:
            raise ChunkIndexMismatch()
        entries = []
        orders: set[int] = set()
        for rank, hit in enumerate(result.evidence, start=1):
            chunk = hit.chunk
            if (
                chunk.book_id != book_id
                or chunk.ord < 0
                or chunk.ord in orders
                or chunk.char_start < 0
                or not chunk.text.strip()
                or chunk.char_end - chunk.char_start != len(chunk.text)
                or (chunk.page_start is None) != (chunk.page_end is None)
                or (chunk.page_start is not None and chunk.page_start < 1)
                or (
                    chunk.page_start is not None
                    and chunk.page_end is not None
                    and chunk.page_end < chunk.page_start
                )
            ):
                raise ChunkIndexMismatch()
            orders.add(chunk.ord)
            entries.append(Citation(
                citation_id=f"C{rank}", book_id=book_id, index_version=result.index_version,
                ord=chunk.ord, text=chunk.text, heading_path=chunk.heading_path,
                page_start=chunk.page_start, page_end=chunk.page_end,
                char_start=chunk.char_start, char_end=chunk.char_end,
            ))
        return cls(uuid4(), tuple(entries), result.failed_sources, result.rerank_status)

    def validate(self, evidence_id: UUID, numbers: Sequence[str]) -> "CitationCheck":
        if evidence_id != self.id:
            raise ValueError("answer belongs to a different evidence table")
        by_number = {entry.citation_id: entry for entry in self.entries}
        unique = tuple(dict.fromkeys(numbers))
        return CitationCheck(
            citations=tuple(by_number[number] for number in unique if number in by_number),
            unknown_numbers=tuple(number for number in unique if number not in by_number),
        )


class CitationCheck(BaseModel):
    model_config = ConfigDict(frozen=True)

    citations: tuple[ReadingCitation, ...]
    unknown_numbers: tuple[str, ...]


BookLocationStatus = Literal["page", "passage", "stale", "unavailable"]
LocationStatus = BookLocationStatus | Literal["web"]


@dataclass(frozen=True)
class ResolvedCitation:
    citation: ReadingCitation
    location: LocationStatus


def resolve_citation(citation: ReadingCitation, current_version: IndexVersion | None) -> ResolvedCitation:
    if isinstance(citation, WebCitation):
        return ResolvedCitation(citation, "web")
    if current_version is None:
        return ResolvedCitation(citation, "unavailable")
    if citation.index_version != current_version:
        return ResolvedCitation(citation, "stale")
    return ResolvedCitation(citation, "page" if citation.page_start is not None else "passage")
