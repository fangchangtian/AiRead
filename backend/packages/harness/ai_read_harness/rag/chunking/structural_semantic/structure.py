"""Map paragraph and sentence boundaries to normalized document text."""

import re
from dataclasses import dataclass, field

from ai_read_harness.rag.parsing.types import ParsedDocument

_SENTENCE_END = re.compile(r'[。！？!?]+[」』”’）】》"]*|\.(?=\s|$)')
_TERMINAL = re.compile(r'[。！？!?.][」』”’）】》"]*\s*$')
_QUESTION_END = re.compile(r'[？?][」』”’）】》"]*\s*$')
_QUOTES = {"「": "」", "『": "』", "“": "”", "‘": "’"}
_TOPIC_SHIFT = ("接下来", "换一个", "下面我们谈", "再来看")
_PARAGRAPH_TOPIC_SHIFT = (*_TOPIC_SHIFT, "所以为什么我们讲", "我在这里再多说两句")
_ANSWER_START = re.compile(
    r"答案是|(?:有的|没有|是的|不是|对的|没错|当然)(?:$|[\s，。！？、,:：.!?])"
    r"|(?:yes|no|the answer|the explanation)\b",
    re.IGNORECASE,
)
_EXAMPLE_START = ("例如", "比如", "举个例子", "就问你")


@dataclass(frozen=True, slots=True)
class Unit:
    start: int
    end: int
    page: int | None
    page_offset: int | None
    paragraph_start: bool
    protected_start: bool
    topic_start: bool = False
    continuation_start: bool = False


@dataclass(slots=True)
class Section:
    heading_path: tuple[str, ...] = ()
    units: list[Unit] = field(default_factory=list)


def structure(
    document: ParsedDocument, max_chars: int, *, paragraph_boundaries: bool = False
) -> tuple[str, list[Section]]:
    """Use end-exclusive Python character offsets in blocks joined with '\\n\\n'."""
    if max_chars <= 0:
        raise ValueError("Expected a positive chunk length")
    sections = [Section()]
    heading_stack: list[tuple[int, str]] = []
    texts: list[str] = []
    cursor = 0
    previous = None

    source = document.source_text
    for block in document.blocks:
        text = block.text.strip()
        if not text:
            continue
        leading_spaces = len(block.text) - len(block.text.lstrip())
        if source is not None:
            pos = block.source_start
            if pos is None or pos < cursor or not source.startswith(block.text, pos) or source[cursor:pos].strip():
                raise ValueError("Invalid document source offsets")
            cursor = pos + leading_spaces
        if block.kind == "heading":
            while heading_stack and heading_stack[-1][0] >= block.level:
                heading_stack.pop()
            heading_stack.append((block.level, text))
            sections.append(Section(tuple(title for _, title in heading_stack)))

        page_continuation = (
            previous is not None
            and previous.page is not None
            and block.page == previous.page + 1
            and not _TERMINAL.search(previous.text)
        )
        protected = (
            previous is not None
            and block.kind != "heading"
            and not text.startswith(_TOPIC_SHIFT)
            and (
                previous.kind == "heading"
                or _QUESTION_END.search(previous.text)
                or page_continuation
            )
        )
        start = 0
        quotes: list[str] = []
        after_question = False
        sentence_ends = [match.end() for match in _SENTENCE_END.finditer(text)]
        if not sentence_ends or sentence_ends[-1] != len(text):
            sentence_ends.append(len(text))
        for end in sentence_ends:
            sentence_start = True
            while start < end:
                while start < end and text[start].isspace():
                    start += 1
                if start == end:
                    break
                stop = min(start + max_chars, end)
                page_offset = block.page_char_start
                topic_start = continuation_start = False
                if (
                    paragraph_boundaries
                    and sentence_start
                    and block.kind == "paragraph"
                ):
                    topic_start = not quotes and text.startswith(
                        _PARAGRAPH_TOPIC_SHIFT, start
                    )
                    if not topic_start:
                        continuation_start = (
                            start == 0
                            and previous is not None
                            and (
                                previous.kind == "heading"
                                or page_continuation
                                or text.startswith(_EXAMPLE_START)
                                or bool(
                                    _QUESTION_END.search(previous.text)
                                    and _ANSWER_START.match(text)
                                )
                            )
                        ) or bool(after_question and _ANSWER_START.match(text, start))
                sections[-1].units.append(
                    Unit(
                        start=cursor + start,
                        end=cursor + stop,
                        page=block.page,
                        page_offset=(
                            page_offset + leading_spaces + start
                            if page_offset is not None
                            else None
                        ),
                        paragraph_start=start == 0,
                        protected_start=(
                            bool(protected)
                            if start == 0
                            else bool(
                                quotes
                                or (
                                    after_question
                                    and not text.startswith(_TOPIC_SHIFT, start)
                                )
                            )
                        ),
                        topic_start=topic_start,
                        continuation_start=continuation_start,
                    )
                )
                fragment = text[start:stop]
                for char in fragment:
                    if char in _QUOTES:
                        quotes.append(_QUOTES[char])
                    elif quotes and char == quotes[-1]:
                        quotes.pop()
                after_question = bool(_QUESTION_END.search(fragment))
                start = stop
                sentence_start = False
        previous = block
        if source is not None:
            cursor = pos + len(block.text)
        else:
            texts.append(text)
            cursor += len(text) + 2

    if source is not None:
        if source[cursor:].strip():
            raise ValueError("Incomplete source coverage")
        return source, [section for section in sections if section.units]

    return "\n\n".join(texts), [section for section in sections if section.units]
