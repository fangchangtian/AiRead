import json
from dataclasses import dataclass
from typing import cast

from ai_read_harness.context.compressor.base import ExtractiveSummary
from ai_read_harness.context.contracts import ContextCandidate
from app.modules.reading.citations import EvidenceTable, ReadingCitation, WebCitation
from app.modules.reading.position import ReadingPosition
from app.modules.reading.state import CompletedTurn


@dataclass(frozen=True, slots=True)
class ReadingAnswerContext:
    evidence: EvidenceTable
    payload: str
    has_summary: bool
    selected: tuple[ContextCandidate, ...] = ()
    position: ReadingPosition | None = None


def _summary_data(summary: object) -> object:
    return summary.model_dump(mode="json") if isinstance(summary, ExtractiveSummary) else summary


def _render_evidence(entry: ReadingCitation, position: ReadingPosition | None) -> dict[str, str | int]:
    data: dict[str, str | int] = {"id": entry.citation_id, "text": entry.text}
    if isinstance(entry, WebCitation):
        return {**data, "source": "web", "title": entry.title, "url": str(entry.url)}
    if position is not None:
        if entry.ord == position.selected_ord:
            data["relation"] = "selected_passage"
        elif entry.ord == position.following_ord:
            data["relation"] = "following_passage"
            data["overlap_chars"] = position.overlap_chars
    return data


def render_selected_context(
    base: dict, items: tuple[ContextCandidate, ...], *, position: ReadingPosition | None = None,
) -> str:
    data = {**base, "history": [], **({"evidence": []} if "policy" in base else {})}
    for item in sorted(items, key=lambda value: (value.order, value.candidate_id)):
        if item.kind == "reading_turn":
            turn = cast(CompletedTurn, item.payload)
            data["history"].append({"question": turn.question, "answer": turn.answer})
        elif item.kind == "evidence":
            entry = cast(ReadingCitation, item.payload)
            data["evidence"].append(_render_evidence(entry, position))
        elif item.kind == "memory":
            data["history_summary"] = _summary_data(item.payload)
        elif item.kind == "previous_citation_chapter":
            data["previous_citation_chapter"] = item.payload
    return json.dumps(data, ensure_ascii=False)


def render_reading_payload(
    base: dict, history: list[dict[str, str]], *, evidence: tuple[ReadingCitation, ...] | None = None,
    summary: object = None,
    position: ReadingPosition | None = None,
) -> str:
    data = {**base, "history": history}
    if evidence is not None:
        data["evidence"] = [_render_evidence(entry, position) for entry in evidence]
    if summary:
        data["history_summary"] = _summary_data(summary)
    return json.dumps(data, ensure_ascii=False)
