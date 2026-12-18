from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class RetrievedChunk:
    book_id: str
    ord: int
    score: float
    text: str
    heading_path: tuple[str, ...]
    page_start: int | None
    page_end: int | None
    char_start: int
    char_end: int


@dataclass(frozen=True, slots=True)
class RankedEvidence:
    chunk: RetrievedChunk
    vector_rank: int | None
    keyword_rank: int | None
    fusion_score: float
    rerank_score: float | None = None


RerankStatus = Literal["disabled", "skipped", "applied", "degraded"]
