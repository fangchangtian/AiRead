import re
import unicodedata
from collections.abc import Sequence

from ai_read_harness.context.compressor.base import (
    EXCERPT_LENGTH,
    EXCERPTS_PER_KIND,
    SUMMARY_SOURCE_LIMIT,
    ExtractiveSummary,
    SummaryExcerpt,
    SummaryKind,
    SummaryTurn,
)


def excerpt_key(text: str) -> str:
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text).casefold())


_SENTENCE = re.compile(r"[^\n。！？!?]+[。！？!?]?")
_CITATION = re.compile(r"\[C\d+\]")
_CONSTRAINT = re.compile(
    r"^(?:(?:请)?(?:只(?:用|看|回答|引用)|仅(?:用|限|引用)|不要|请勿|必须|不得)|(?:please\s+)?(?:only|must|do not)\b)",
    re.I,
)
_OPEN_QUESTION = re.compile(
    r"未解决|待确认|待核实|暂未|以后再|\bunresolved\b|\bto verify\b", re.I
)


def extract_summary(turns: Sequence[SummaryTurn]) -> ExtractiveSummary | None:
    """Quote bounded user-authored spans. Each tuple is (turn ID, question), in commit order."""
    groups: dict[SummaryKind, list[SummaryExcerpt]] = {
        "constraint": [],
        "open_question": [],
        "topic": [],
    }
    seen: set[str] = set()
    for turn_id, question in reversed(turns[-SUMMARY_SOURCE_LIMIT:]):
        for match in _SENTENCE.finditer(question[:512]):
            sentence = match[0].strip()
            if not any(char.isalnum() for char in sentence) or _CITATION.search(
                sentence
            ):
                continue
            kind: SummaryKind = "topic"
            if _OPEN_QUESTION.search(sentence):
                kind = "open_question"
            elif _CONSTRAINT.search(sentence):
                kind = "constraint"
            text = sentence[:EXCERPT_LENGTH].rstrip()
            key = excerpt_key(text)
            if len(groups[kind]) >= EXCERPTS_PER_KIND or key in seen:
                continue
            groups[kind].append(SummaryExcerpt(kind=kind, turn_id=turn_id, text=text))
            seen.add(key)
        if all(len(group) == EXCERPTS_PER_KIND for group in groups.values()):
            break
    excerpts = tuple(item for group in groups.values() for item in group)
    if not excerpts:
        return None
    return ExtractiveSummary(
        covered_turn_count=len(turns),
        covered_through_turn_id=turns[-1][0],
        excerpts=excerpts,
    )
