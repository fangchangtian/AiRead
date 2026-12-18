"""Build paragraph candidates, then merge neighbors within a section."""

from bisect import bisect_right

from ai_read_harness.rag.chunking.options import ChunkingOptions
from ai_read_harness.rag.ports import Embedder

from .semantic import cosine_similarity, paragraph_vectors
from .structure import Unit


def _candidates(units: list[Unit], settings: ChunkingOptions) -> list[tuple[int, int]]:
    boundaries = [0]
    boundaries.extend(
        index
        for index, unit in enumerate(units[1:], 1)
        if unit.paragraph_start or unit.topic_start
    )
    boundaries.append(len(units))
    ends = [unit.end for unit in units]
    fine_limit = min(settings.paragraph_max_chars, settings.max_chars)
    candidates: list[tuple[int, int]] = []
    for start, stop in zip(boundaries, boundaries[1:]):
        while start < stop:
            limit = bisect_right(ends, units[start].start + fine_limit, start, stop)
            cut = limit
            if limit < stop:
                cut = next(
                    (
                        index
                        for index in range(limit, start, -1)
                        if not units[index].protected_start
                    ),
                    limit,
                )
            if (
                candidates
                and units[start].continuation_start
                and units[cut - 1].end - units[candidates[-1][0]].start
                <= settings.max_chars
            ):
                candidates[-1] = (candidates[-1][0], cut)
            else:
                candidates.append((start, cut))
            start = cut
    return candidates


def _fits_target(
    left: int, right: int, combined: int, settings: ChunkingOptions
) -> bool:
    return min(left, right) < settings.min_chars or abs(
        combined - settings.target_chars
    ) <= abs(left - settings.target_chars)


async def paragraph_ranges(
    text: str, units: list[Unit], settings: ChunkingOptions, embedder: Embedder | None
) -> list[tuple[int, int]]:
    candidates = _candidates(units, settings)
    if embedder is None or len(candidates) < 2:
        return candidates

    starts = [units[start].start for start, _ in candidates]
    ends = [units[end - 1].end for _, end in candidates]
    lengths = [end - start for start, end in zip(starts, ends, strict=True)]
    joins = [
        index
        for index in range(1, len(candidates))
        if not units[candidates[index][0]].topic_start
        and ends[index] - starts[index - 1] <= settings.max_chars
    ]
    active = sorted({side for index in joins for side in (index - 1, index)})
    vectors = dict(
        zip(
            active,
            await paragraph_vectors(
                [text[starts[index] : ends[index]] for index in active], embedder
            ),
            strict=True,
        )
    )
    scores = {
        index: cosine_similarity(vectors[index - 1], vectors[index]) for index in joins
    }

    merged: list[tuple[int, int]] = []
    first = 0
    current_vector = vectors.get(first)
    for index in range(1, len(candidates)):
        score = scores.get(index, -1.0)
        left_length = ends[index - 1] - starts[first]
        combined_length = ends[index] - starts[first]
        short = lengths[index] < settings.paragraph_min_chars
        right_score = scores.get(index + 1, -1.0)
        prefer_right = (
            short
            and right_score > score
            and right_score >= settings.paragraph_similarity
            and _fits_target(
                lengths[index],
                lengths[index + 1],
                ends[index + 1] - starts[index],
                settings,
            )
        )
        merge = (
            not prefer_right
            and score >= settings.paragraph_similarity
            and combined_length <= settings.max_chars
            and _fits_target(left_length, lengths[index], combined_length, settings)
            and current_vector is not None
            and cosine_similarity(current_vector, vectors[index])
            >= settings.paragraph_similarity
        )
        if merge:
            # Keep a sum of normalized vectors weighted by their candidate lengths.
            left_weight = lengths[first] if first == index - 1 else 1
            current_vector = [
                left * left_weight + right * lengths[index]
                for left, right in zip(current_vector, vectors[index], strict=True)
            ]
        else:
            merged.append((candidates[first][0], candidates[index - 1][1]))
            first = index
            current_vector = vectors.get(first)
    merged.append((candidates[first][0], candidates[-1][1]))
    return merged
