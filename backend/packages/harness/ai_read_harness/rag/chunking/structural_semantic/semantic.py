"""Score possible breaks with the similarity of their surrounding sentences."""

import math

from ai_read_harness.rag.ports import Embedder

from .structure import Unit


async def semantic_breaks(
    text: str,
    units: list[Unit],
    embedder: Embedder,
    percentile: float,
) -> dict[int, float]:
    candidates = [
        index
        for index in range(1, len(units))
        if units[index].paragraph_start and not units[index].protected_start
    ]
    if not candidates:
        return {}

    windows: list[str] = []
    for index in candidates:
        start = units[max(0, index - 3)].start
        left_end = units[index - 1].end
        right_start = units[index].start
        end = units[min(len(units), index + 3) - 1].end
        windows.extend(
            (
                text[max(start, left_end - 800) : left_end],
                text[right_start : min(end, right_start + 800)],
            )
        )

    vectors = await embedder.embed(windows)
    if len(vectors) != len(windows):
        raise ValueError("Embedder returned the wrong number of vectors")
    scores = {
        index: cosine_similarity(vectors[2 * offset], vectors[2 * offset + 1])
        for offset, index in enumerate(candidates)
    }
    values = sorted(scores.values())
    if len(values) < 2 or math.isclose(values[0], values[-1], abs_tol=1e-9):
        return {}
    threshold = values[math.ceil(len(values) * percentile) - 1]
    return {index: score for index, score in scores.items() if score <= threshold}


async def paragraph_vectors(texts: list[str], embedder: Embedder) -> list[list[float]]:
    if not texts:
        return []
    vectors = await embedder.embed(texts)
    if len(vectors) != len(texts):
        raise ValueError("Embedder returned the wrong number of vectors")
    normalized = []
    for vector in vectors:
        norm = math.hypot(*vector)
        if not norm or not math.isfinite(norm):
            raise ValueError("Embedder returned a zero or non-finite vector")
        normalized.append([value / norm for value in vector])
    return normalized


def cosine_similarity(left: list[float], right: list[float]) -> float:
    left_norm, right_norm = math.hypot(*left), math.hypot(*right)
    if not left_norm or not right_norm or not math.isfinite(left_norm + right_norm):
        raise ValueError("Embedder returned a zero or non-finite vector")
    return math.fsum(
        (a / left_norm) * (b / right_norm) for a, b in zip(left, right, strict=True)
    )
