from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class PageSpan:
    page: int
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class Chunk:
    ord: int
    text: str
    heading_path: tuple[str, ...]
    page_start: int | None
    page_end: int | None
    char_start: int
    char_end: int
    page_spans: tuple[PageSpan, ...]
    strategy_version: str
