import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from math import isfinite
from time import perf_counter
from typing import Protocol

from structlog import get_logger

from ai_read_harness.exceptions import HarnessError
from ai_read_harness.rag.ports import MAX_VECTOR_CANDIDATES, Reranker, RerankError, RerankInputTooLarge
from ai_read_harness.rag.retrieval.fusion import fuse_rankings
from ai_read_harness.rag.types import RankedEvidence, RerankStatus, RetrievedChunk

logger = get_logger(__name__)
MAX_KEYWORD_CANDIDATES = 100


class RecallUnavailable(HarnessError):
    """A recall backend failed and another branch may still provide evidence."""


class HybridRecallUnavailable(HarnessError):
    def __init__(self, failed_sources: tuple[str, ...]) -> None:
        super().__init__("No evidence returned while recall was degraded")
        self.failed_sources = failed_sources


class ScopedRetriever(Protocol):
    async def __call__(self, query: str, *, limit: int) -> list[RetrievedChunk]: ...


@dataclass(frozen=True, slots=True)
class HybridOptions:
    vector_k: int
    keyword_k: int
    rrf_k: int
    rerank_candidates: int
    final_k: int
    recall_timeout_seconds: float
    rerank_budget_seconds: float

    def __post_init__(self) -> None:
        if self.vector_k > MAX_VECTOR_CANDIDATES or self.keyword_k > MAX_KEYWORD_CANDIDATES:
            raise ValueError("hybrid retrieval allows at most 100 candidates per source")
        if not self.final_k <= self.rerank_candidates <= self.vector_k + self.keyword_k:
            raise ValueError("require final_k <= rerank_candidates <= vector_k + keyword_k")


@dataclass(frozen=True, slots=True)
class HybridResult:
    evidence: tuple[RankedEvidence, ...]
    failed_sources: tuple[str, ...]
    rerank_status: RerankStatus
    rerank_reason: str | None


@dataclass(frozen=True, slots=True)
class _Branch:
    chunks: Sequence[RetrievedChunk]
    elapsed_ms: float
    failure: str | None = None


class HybridPipeline:
    def __init__(self, config: HybridOptions, reranker: Reranker | None) -> None:
        self._config = config
        self._reranker = reranker

    async def _recall(
        self, retriever: ScopedRetriever, query: str, limit: int
    ) -> _Branch:
        started = perf_counter()
        try:
            async with asyncio.timeout(self._config.recall_timeout_seconds):
                chunks = await retriever(query, limit=limit)
        except (RecallUnavailable, TimeoutError) as error:
            return _Branch((), _elapsed_ms(started), type(error).__name__)
        return _Branch(chunks, _elapsed_ms(started))

    async def retrieve(
        self,
        book_id: str,
        query: str,
        *,
        vector: ScopedRetriever,
        keyword: ScopedRetriever,
        validate_snapshot: Callable[[], Awaitable[None]] | None = None,
    ) -> HybridResult:
        started = perf_counter()
        config = self._config
        branches = (
            asyncio.create_task(self._recall(vector, query, config.vector_k)),
            asyncio.create_task(self._recall(keyword, query, config.keyword_k)),
        )
        combined = asyncio.gather(*branches)
        try:
            vector, keyword = await asyncio.shield(combined)
        finally:
            for branch in branches:
                if not branch.done():
                    branch.cancel()
            await asyncio.gather(combined, *branches, return_exceptions=True)

        failed = tuple(source for source, branch in (("vector", vector), ("keyword", keyword))
                       if branch.failure is not None)
        log_data = {
            "vector_candidates": len(vector.chunks), "keyword_candidates": len(keyword.chunks),
            "vector_ms": vector.elapsed_ms, "keyword_ms": keyword.elapsed_ms,
            "vector_failure": vector.failure, "keyword_failure": keyword.failure,
            "rrf_k": config.rrf_k, "vector_k": config.vector_k, "keyword_k": config.keyword_k,
            "rerank_candidates": config.rerank_candidates, "final_k": config.final_k,
        }
        if validate_snapshot is not None:
            await validate_snapshot()
        if failed and not (vector.chunks or keyword.chunks):
            logger.warning("hybrid_retrieval_unavailable", elapsed_ms=_elapsed_ms(started), **log_data)
            raise HybridRecallUnavailable(failed)

        evidence = fuse_rankings(book_id, vector.chunks, keyword.chunks, rrf_k=config.rrf_k)
        candidates = evidence[:config.rerank_candidates]
        rerank_started = perf_counter()
        ranked, status, reason = await self._rerank(query, candidates)
        rerank_ms = _elapsed_ms(rerank_started)
        if validate_snapshot is not None and status in {"applied", "degraded"}:
            await validate_snapshot()
        result = HybridResult(tuple(ranked), failed, status, reason)
        logger.info(
            "hybrid_retrieval_completed", **log_data, distinct_candidates=len(evidence),
            overlap=sum(hit.vector_rank is not None and hit.keyword_rank is not None for hit in evidence),
            truncated_candidates=len(evidence) - len(candidates), returned=len(ranked),
            rerank_status=status, rerank_reason=reason, rerank_ms=rerank_ms,
            elapsed_ms=_elapsed_ms(started),
        )
        return result

    async def _rerank(
        self, query: str, candidates: list[RankedEvidence]
    ) -> tuple[list[RankedEvidence], RerankStatus, str | None]:
        baseline = candidates[:self._config.final_k]
        if self._reranker is None:
            return baseline, "disabled", None
        if len(candidates) < 2:
            return baseline, "skipped", "insufficient_candidates"
        try:
            async with asyncio.timeout(self._config.rerank_budget_seconds):
                hits = await self._reranker.rerank(
                    query=query,
                    documents=[item.chunk.text for item in candidates],
                    top_n=len(baseline),
                )
        except RerankInputTooLarge:
            return baseline, "skipped", "input_budget"
        except (RerankError, TimeoutError) as error:
            return baseline, "degraded", type(error).__name__
        if (
            len(hits) != len(baseline)
            or len({hit.index for hit in hits}) != len(hits)
            or any(type(hit.index) is not int or not 0 <= hit.index < len(candidates)
                   or not isfinite(hit.score) for hit in hits)
        ):
            return baseline, "degraded", "invalid_response"
        ordered = sorted(hits, key=lambda hit: (-hit.score, hit.index))
        return [
            replace(candidates[hit.index], rerank_score=hit.score) for hit in ordered
        ], "applied", None


def _elapsed_ms(started: float) -> float:
    return round((perf_counter() - started) * 1000, 1)
