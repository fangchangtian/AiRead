from collections.abc import Sequence
from dataclasses import replace

from ai_read_harness.rag.types import RankedEvidence, RetrievedChunk


class InconsistentCandidates(Exception):
    """The returned candidates disagree on a source passage."""


def _positions(
    chunks: Sequence[RetrievedChunk], book_id: str
) -> dict[int, tuple[int, RetrievedChunk]]:
    ranked: dict[int, tuple[int, RetrievedChunk]] = {}
    for chunk in chunks:
        if chunk.book_id != book_id:
            raise InconsistentCandidates()
        previous = ranked.get(chunk.ord)
        if previous is not None:
            if not _same_passage(previous[1], chunk):
                raise InconsistentCandidates()
            continue
        ranked[chunk.ord] = len(ranked) + 1, chunk
    return ranked


def _same_passage(left: RetrievedChunk, right: RetrievedChunk) -> bool:
    return replace(left, score=right.score) == right


def fuse_rankings(
    book_id: str,
    vector: Sequence[RetrievedChunk],
    keyword: Sequence[RetrievedChunk],
    *,
    rrf_k: int,
) -> list[RankedEvidence]:
    """Merge two ranked lists of chunks from a single validated version."""
    vector_positions = _positions(vector, book_id)
    keyword_positions = _positions(keyword, book_id)
    evidence = []
    for order in vector_positions.keys() | keyword_positions.keys():
        vector_hit = vector_positions.get(order)
        keyword_hit = keyword_positions.get(order)
        if vector_hit and keyword_hit and not _same_passage(vector_hit[1], keyword_hit[1]):
            raise InconsistentCandidates()
        vector_rank = vector_hit[0] if vector_hit else None
        keyword_rank = keyword_hit[0] if keyword_hit else None
        score = sum(1 / (rrf_k + rank) for rank in (vector_rank, keyword_rank) if rank is not None)
        hit = vector_positions[order] if vector_hit else keyword_positions[order]
        evidence.append(RankedEvidence(hit[1], vector_rank, keyword_rank, score))
    return sorted(evidence, key=lambda item: (
        -item.fusion_score,
        min(rank for rank in (item.vector_rank, item.keyword_rank) if rank is not None),
        item.chunk.ord,
    ))
