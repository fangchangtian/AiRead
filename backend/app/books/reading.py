"""Bounded operations on a single canonical document."""

from bisect import bisect_right
from .indexing import passage, SearchIndex


def visible_version(version, body, end):
    """TOC entries may be page-level approximations. Hide uncertain titles."""
    if end == version.length:
        return version

    def visible(c):
        if c.start >= end:
            return False
        if version.pages:
            following = bisect_right(version.pages, c.start)
            if following < len(version.pages) and version.pages[following] <= end:
                return True
        # For Markdown require the complete heading. On a partial PDF/EPUB
        # page require the title itself to have already appeared.
        return body.find(c.title, c.start, end) >= 0

    return version.model_copy(
        update={
            "chapters": [c for c in version.chapters if visible(c)],
            "pages": [p for p in version.pages if p < end],
            "length": end,
        }
    )


def chapters(version, end):
    entries = []
    stack = []
    for c in version.chapters:
        if c.start >= end:
            continue
        while stack and stack[-1]["level"] >= c.level:
            stack.pop()["end"] = c.start
        item = dict(level=c.level, title=c.title[:120], start=c.start, end=end)
        entries.append(item)
        stack.append(item)
    return entries


def search_passages(version, body, start, end, query, limit, mode):
    if mode == "exact":
        i = start
        while limit:
            i = body.find(query, i, end)
            if i < 0:
                break
            j = i + len(query)
            yield passage(version, body, max(start, i - 100), min(end, j + 100)), (i, j)
            i += 1
            limit -= 1
    else:
        for hit in SearchIndex().search_range(version, body, start, end, query, limit):
            yield hit, None
