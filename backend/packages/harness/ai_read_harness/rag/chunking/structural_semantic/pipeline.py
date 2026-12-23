from bisect import bisect_right

from ai_read_harness.rag.chunking.models import Chunk, PageSpan
from ai_read_harness.rag.chunking.options import ChunkingOptions
from ai_read_harness.rag.parsing.types import ParsedDocument
from ai_read_harness.rag.ports import Embedder

from .paragraphs import _candidates, paragraph_ranges
from .semantic import semantic_breaks
from .structure import Unit, structure


async def run(
    document: ParsedDocument,
    settings: ChunkingOptions,
    *,
    embedder: Embedder | None = None,
) -> list[Chunk]:
    if settings.strategy == "paragraph-v2":
        return await _chunk_paragraphs(document, settings, embedder)

    text, sections = structure(document, settings.max_chars)
    use_semantics = settings.semantic_enabled and embedder is not None
    version = "semantic-v1" if use_semantics else "structure-v1"
    chunks: list[Chunk] = []
    for section in sections:
        units = section.units
        scores = (
            await semantic_breaks(text, units, embedder, settings.semantic_percentile)
            if settings.semantic_enabled and embedder is not None
            else {}
        )
        _append_section(text, section, settings, scores, version, chunks)
    return chunks


def structural_chunks(
    document: ParsedDocument, settings: ChunkingOptions
) -> list[Chunk]:
    """Synchronous structure-only path for CPU workers without an embedder."""
    text, sections = structure(document, settings.max_chars)
    chunks = []
    for section in sections:
        _append_section(text, section, settings, {}, "structure-v1", chunks)
    return chunks


def _append_section(text, section, settings, scores, version, chunks):
    units = section.units
    ends = [unit.end for unit in units]
    start = 0
    previous_end = 0
    while start < len(units):
        offset = units[start].start
        limit = bisect_right(ends, offset + settings.max_chars, lo=start)
        if limit <= previous_end:
            start = previous_end
            continue
        end = _choose_end(units, scores, settings, start, previous_end, limit)
        chunks.append(
            _make_chunk(
                text, units[start:end], section.heading_path, len(chunks), version
            )
        )
        if end == len(units):
            break
        previous_end = end
        start = max(start + 1, end - settings.overlap_sentences)


def paragraph_chunks(document: ParsedDocument, settings: ChunkingOptions) -> list[Chunk]:
    """Use the same paragraph boundaries for local ingestion and scoped search."""
    fine_limit = min(settings.paragraph_max_chars, settings.max_chars)
    text, sections = structure(document, fine_limit, paragraph_boundaries=True)
    chunks: list[Chunk] = []
    for section in sections:
        for start, end in _candidates(section.units, settings):
            chunks.append(
                _make_chunk(
                    text,
                    section.units[start:end],
                    section.heading_path,
                    len(chunks),
                    "paragraph-structure-v2",
                )
            )
    return chunks


async def _chunk_paragraphs(
    document: ParsedDocument, settings: ChunkingOptions, embedder: Embedder | None
) -> list[Chunk]:
    if not settings.semantic_enabled or embedder is None:
        return paragraph_chunks(document, settings)
    fine_limit = min(settings.paragraph_max_chars, settings.max_chars)
    text, sections = structure(document, fine_limit, paragraph_boundaries=True)
    version = "paragraph-v2"
    chunks: list[Chunk] = []
    for section in sections:
        ranges = await paragraph_ranges(
            text, section.units, settings, embedder
        )
        for start, end in ranges:
            chunks.append(
                _make_chunk(
                    text,
                    section.units[start:end],
                    section.heading_path,
                    len(chunks),
                    version,
                )
            )
    return chunks


def _make_chunk(
    text: str,
    units: list[Unit],
    heading_path: tuple[str, ...],
    order: int,
    version: str,
) -> Chunk:
    start, end = units[0].start, units[-1].end
    pages = [unit.page for unit in units if unit.page is not None]
    return Chunk(
        ord=order,
        text=text[start:end],
        heading_path=heading_path,
        page_start=pages[0] if pages else None,
        page_end=pages[-1] if pages else None,
        char_start=start,
        char_end=end,
        page_spans=_page_spans(units),
        strategy_version=version,
    )


def _choose_end(
    units: list[Unit],
    scores: dict[int, float],
    settings: ChunkingOptions,
    start: int,
    previous_end: int,
    limit: int,
) -> int:
    offset = units[start].start
    semantic_origin = units[previous_end - 1].end if previous_end > start else offset
    if limit == len(units):
        candidates = [
            end
            for end in scores
            if max(start, previous_end) < end < limit
            and units[end - 1].end - offset >= settings.min_chars
            and units[end - 1].end - semantic_origin >= settings.semantic_min_gap_chars
            and units[-1].end - units[end].start >= settings.min_chars
        ]
        return min(candidates, key=scores.__getitem__) if candidates else limit

    candidates = range(max(start, previous_end) + 1, limit + 1)

    def rank(end: int) -> tuple[bool, bool, bool, bool, float, int]:
        length = units[end - 1].end - offset
        boundary = units[end]
        semantic = (
            end in scores
            and units[end - 1].end - semantic_origin >= settings.semantic_min_gap_chars
        )
        return (
            boundary.protected_start,
            length < settings.min_chars,
            not semantic,
            not boundary.paragraph_start,
            scores[end] if semantic else 0.0,
            abs(length - settings.target_chars),
        )

    return min(candidates, key=rank)


def _page_spans(units: list[Unit]) -> tuple[PageSpan, ...]:
    spans: list[PageSpan] = []
    for unit in units:
        if unit.page is None or unit.page_offset is None:
            continue
        end = unit.page_offset + unit.end - unit.start
        if spans and spans[-1].page == unit.page:
            spans[-1] = PageSpan(unit.page, spans[-1].start, end)
        else:
            spans.append(PageSpan(unit.page, unit.page_offset, end))
    return tuple(spans)
