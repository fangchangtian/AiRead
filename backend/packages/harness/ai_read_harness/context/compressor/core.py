from dataclasses import dataclass, replace
from typing import Mapping, Protocol

from ..budget import ContextBudget
from ..candidates import normalize
from ..contracts import ContextCandidate
from ..recovery import digest
from ..strategy import Rule, SelectionResult, group
from .strategies.structured import project_tool_candidate


@dataclass(frozen=True, slots=True)
class CandidateReplacement:
    source_candidate_ids: tuple[str, ...]
    replacement: ContextCandidate


@dataclass(frozen=True, slots=True)
class CompressionRequest:
    candidates: tuple[ContextCandidate, ...]
    selection: SelectionResult
    budget: ContextBudget
    constraints: Mapping
    tool_output_fields: Mapping


@dataclass(frozen=True, slots=True)
class CompressionResult:
    replacements: tuple[CandidateReplacement, ...]


class CompressionStrategy(Protocol):
    name: str
    version: str

    def compress(self, request: CompressionRequest) -> CompressionResult: ...


@dataclass(frozen=True, slots=True)
class FieldProjection:
    name: str = "tool_fields"
    version: str = "1"

    def compress(self, request):
        rows = []
        for c in request.candidates:
            if c.kind != "tool_interaction" or request.constraints[c.candidate_id] in (
                Rule.REQUIRE,
                Rule.OMIT,
            ):
                continue
            new = project_tool_candidate(c, request.tool_output_fields)
            if new != c:
                rows.append(CandidateReplacement((c.candidate_id,), new))
        return CompressionResult(tuple(rows))


@dataclass(frozen=True, slots=True)
class CompressionSpec:
    strategies: tuple[CompressionStrategy, ...] = (FieldProjection(),)
    max_rounds: int = 1
    allow_required: bool = False
    always: bool = False


@dataclass(frozen=True, slots=True)
class CompressionReport:
    name: str
    version: str
    status: str
    sources: tuple[str, ...]
    results: tuple[str, ...]
    elapsed_ms: float
    before: int
    after: int
    reason: str | None = None
    same_material_savings: int | None = None


def apply(request, result, allow_required):
    by_id = {c.candidate_id: c for c in request.candidates}
    used = set()
    changes = {}
    ancestry = {}
    for row in result.replacements:
        ids = row.source_candidate_ids
        new = row.replacement
        if (
            not ids
            or len(set(ids)) != len(ids)
            or used.intersection(ids)
            or not set(ids) <= by_id.keys()
        ):
            raise ValueError("Invalid replacement sources")
        used.update(ids)
        orig = by_id[ids[0]]
        for i in ids:
            if request.constraints[i] == Rule.OMIT or (
                request.constraints[i] == Rule.REQUIRE and not allow_required
            ):
                raise ValueError("Protected candidate")
        if len(ids) == 1:
            if replace(new, payload=orig.payload) != orig:
                raise ValueError("Lost candidate identity")
            if orig.kind == "tool_interaction" and new != project_tool_candidate(
                orig, request.tool_output_fields
            ):
                raise ValueError("Illegal tool projection")
            if orig.kind == "summary" and new.payload != orig.payload:
                raise ValueError("Cannot rewrite an existing summary")
            if orig.kind == "reference":
                text = new.payload.text
                if (
                    new.payload.model_copy(update={"text": orig.payload.text})
                    != orig.payload
                    or not text.endswith("…")
                    or text[:-1] not in orig.payload.text
                ):
                    raise ValueError("Invalid reference clipping")
            if orig.kind == "history" and (
                new.payload.role != orig.payload.role
                or not new.payload.content.endswith("…")
                or new.payload.content[:-1] not in orig.payload.content
            ):
                raise ValueError("Invalid history clipping")
        else:
            if (
                new.kind != "summary"
                or new.candidate_id != "summary:" + digest(ids)
                or new.source_id != new.candidate_id
                or new.group_id is not None
                or new.candidate_id in by_id
                or any(by_id[i].kind != "history" for i in ids)
            ):
                raise ValueError("Invalid summary")
            if (
                not isinstance(new.payload, str)
                or not new.payload.endswith(" …")
                or any(
                    excerpt not in " ".join(by_id[i].payload.content for i in ids)
                    for excerpt in new.payload[:-2].split(" … ")
                )
            ):
                raise ValueError("Summary must quote source history")
            if any(
                group(c) == group(by_id[i]) and c.candidate_id not in ids
                for i in ids
                for c in request.candidates
            ):
                raise ValueError("Split group")
        changes[ids[0]] = new
        ancestry[new.candidate_id] = ids
    items = tuple(
        changes.get(i, c) for i, c in by_id.items() if i not in used or i in changes
    )
    if normalize(items)[1]:
        raise ValueError("Duplicate compressed material")
    return items, ancestry


@dataclass(frozen=True, slots=True)
class TextClip:
    """Opt-in extractive clipping. Original locations stay attached to each reference."""

    max_chars: int
    kinds: tuple[str, ...] = ("reference",)
    name: str = "text_clip"
    version: str = "1"

    def __post_init__(self):
        if self.max_chars <= 0 or not set(self.kinds) <= {"history", "reference"}:
            raise ValueError("Clip only history or reference text")

    def compress(self, request):
        changes = []
        for c in request.candidates:
            if c.kind not in self.kinds or request.constraints[c.candidate_id] in (
                Rule.OMIT,
                Rule.REQUIRE,
            ):
                continue
            field = "text" if c.kind == "reference" else "content"
            text = getattr(c.payload, field)
            if len(text) > self.max_chars + 1:
                clipped = c.payload.model_copy(
                    update={field: text[: self.max_chars] + "…"}
                )
                changes.append(
                    CandidateReplacement((c.candidate_id,), replace(c, payload=clipped))
                )
        return CompressionResult(tuple(changes))


@dataclass(frozen=True, slots=True)
class ExtractHistory:
    """Condense an eligible prefix by quoting user text without generating facts."""

    keep_recent: int = 4
    excerpt_length: int = 80
    name: str = "extract_history"
    version: str = "1"

    def __post_init__(self):
        if self.keep_recent < 0 or self.excerpt_length < 1:
            raise ValueError("Invalid history limits")

    def compress(self, request):
        history = sorted(
            (c for c in request.candidates if c.kind == "history"),
            key=lambda c: c.order,
        )
        prefix = []
        for c in history[: len(history) - min(len(history), self.keep_recent)]:
            if c.group_id or request.constraints[c.candidate_id] in (
                Rule.REQUIRE,
                Rule.OMIT,
            ):
                break
            prefix.append(c)
        excerpts = [
            c.payload.content[: self.excerpt_length]
            for c in prefix
            if c.payload.role == "user"
        ]
        if len(prefix) < 2 or not excerpts:
            return CompressionResult(())
        ids = tuple(c.candidate_id for c in prefix)
        key = "summary:" + digest(ids)
        summary = ContextCandidate(
            key, "summary", key, prefix[0].order, " … ".join(excerpts) + " …"
        )
        return CompressionResult((CandidateReplacement(ids, summary),))
