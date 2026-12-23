"""Lossless reading projections. Positions count Unicode code points, never bytes."""

import re
from bisect import bisect_right
from .markdown import _HEADING_RE
from .txt import _is_heading
from .types import Block, ParsedDocument


def headings(text: str, *, markdown: bool):
    fence = ""
    for line in re.finditer(r"[^\n]+", text):
        value = line.group().strip()
        if not markdown:
            if _is_heading(value):
                yield (line.start(), 1, value)
            continue
        if fence:
            if value.startswith(fence) and not value.strip(fence[0]):
                fence = ""
            continue
        opening = re.match(r"^```+|^~~~+", value)
        if opening:
            fence = opening.group()
            continue
        match = _HEADING_RE.fullmatch(value)
        if match:
            yield line.start(), len(match[1]), match[2]


def _source_ranges(raw, base, levels, pages):
    """Keep visual lines of paginated prose together without rewriting offsets."""
    start = end = 0
    previous_page = previous_level = 0
    for line in re.finditer(r"[^\n]+", raw):
        if not line.group().strip():
            continue
        pos = base + line.start()
        page = bisect_right(pages, pos)
        level = levels.get(pos, 0)
        if start < end:
            if (
                page
                and page == previous_page
                and not level
                and not previous_level
                and line.start() == end + 1
            ):
                end = line.end()
                continue
            yield start, end, previous_page, previous_level
        start, end = line.span()
        previous_page, previous_level = page, level
    if start < end:
        yield start, end, previous_page, previous_level


def source_windows(
    text: str, *, levels: dict[int, int], pages: list[int], offset: int = 0
):
    """Bound parsing memory for long books and punctuation-heavy documents."""
    start = 0
    while start < len(text):
        end = min(len(text), start + 16384)
        if end < len(text):
            split = max(text.rfind(c, start + 12288, end) for c in "\n。！？.!?")
            if split >= 0:
                end = split + 1
        raw = text[start:end]
        blocks = []
        for a, b, page, level in _source_ranges(raw, offset + start, levels, pages):
            pos = offset + start + a
            blocks.append(
                Block(
                    kind="heading" if level else "paragraph",
                    level=level,
                    text=raw[a:b],
                    source_start=a,
                    page=page or None,
                    page_char_start=pos - pages[page - 1] if page else None,
                )
            )
        yield start, ParsedDocument(tuple(blocks), parser="source", source_text=raw)
        start = end
