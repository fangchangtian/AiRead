from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from ai_read_harness.context.compressor.base import ExtractiveSummary
from ai_read_harness.context.contracts import ContextCandidate
from ai_read_harness.context.providers import ContextKey, ProviderInputs, ProviderResult
from ai_read_harness.context.selector import select_items_that_fit

from app.modules.books.exceptions import BookNotReady
from app.modules.reading.citations import (
    Citation,
    EvidenceTable,
    ReadingCitation,
    WebCitation,
)
from app.modules.reading.contracts import History
from app.modules.reading.memory.service import ReadingMemoryReader
from app.modules.reading.position import ReadingPosition
from app.modules.reading.retrieval import IndexVersion
from app.modules.reading.state import CompletedTurn

LoadPolicy = Callable[[], Awaitable[dict | None]]
READING_HISTORY: ContextKey[History] = ContextKey("reading_history", tuple)
READING_EVIDENCE: ContextKey[EvidenceTable] = ContextKey(
    "reading_evidence", EvidenceTable
)
VISIBLE_EVIDENCE: ContextKey[tuple[ReadingCitation, ...]] = ContextKey(
    "visible_evidence", tuple
)
READING_POLICY: ContextKey[dict[str, str]] = ContextKey("reading_policy", dict)
READING_SUMMARY: ContextKey[ExtractiveSummary | str | None] = ContextKey(
    "reading_summary", (ExtractiveSummary, str, type(None))
)
READING_HISTORY_LIMIT = 32
PREVIOUS_CHAPTER: ContextKey[ContextCandidate | None] = ContextKey(
    "previous_citation_chapter", (ContextCandidate, type(None))
)
MAX_CHAPTER_PATH_CHARS = 256

_POLICY = {
    "divergence": ("medium", ("low", "medium", "high")),
    "experiential_connection": ("low", ("low", "medium", "high")),
    "logical_rigor": ("high", ("medium", "high")),
    "text_grounding": ("strict", ("strong", "strict")),
    "guidance_style": ("socratic", ("socratic", "direct", "analogy")),
}


@dataclass(frozen=True, slots=True)
class ReadingScope:
    user_id: str
    session_id: UUID
    turn_id: UUID
    book_id: str
    index_version: IndexVersion
    config_version: str
    deadline: float | None
    run_id: str
    ensure_active: Callable[[], Awaitable[None]] | None = None
    position: ReadingPosition | None = None
    requested_anchor: bool = False


reading_scope: ContextVar[ReadingScope | None] = ContextVar(
    "reading_context_scope", default=None
)


@dataclass(frozen=True, slots=True)
class ReadingSources:
    stage: Literal["rewrite", "generate"]
    question: str
    output_reserve: int
    history: History
    scope: ReadingScope | None
    evidence: EvidenceTable | None = None
    load_policy: LoadPolicy | None = None
    memory: ReadingMemoryReader | None = None
    token_selection: bool = False


def reading_turn_candidate(turn: CompletedTurn, order: int) -> ContextCandidate:
    turn_id = str(turn.turn_id)
    return ContextCandidate(turn_id, "reading_turn", turn_id, order, turn, turn_id)


async def provide_reading_history(
    sources: ReadingSources, store: ProviderInputs
) -> ProviderResult:
    start = max(0, len(sources.history) - READING_HISTORY_LIMIT)
    candidates = sources.history[start:]
    return ProviderResult(
        {READING_HISTORY: candidates},
        tuple(
            reading_turn_candidate(turn, order)
            for order, turn in enumerate(candidates, start=start)
        ),
        "history_candidate_limit" if start else None,
    )


async def provide_reading_evidence(
    sources: ReadingSources, store: ProviderInputs
) -> ProviderResult:
    if sources.evidence is None:
        raise ValueError("Generation requires an authorized evidence table")
    table = sources.evidence
    scope = sources.scope
    if scope is not None and any(
        isinstance(entry, Citation)
        and (
            entry.book_id != scope.book_id or entry.index_version != scope.index_version
        )
        for entry in table.entries
    ):
        raise BookNotReady("书籍索引已变更，请重新检索")
    items = []
    for rank, entry in enumerate(table.entries):
        if isinstance(entry, WebCitation):
            url = str(entry.url)
            items.append(
                ContextCandidate(
                    f"web:{entry.citation_id}", "evidence", url, rank, entry
                )
            )
            continue
        version = (
            None
            if entry.index_version is None
            else f"{entry.index_version[0].isoformat()}:{entry.index_version[1]}"
        )
        source_id = f"{entry.book_id}:{version}:{entry.ord}"
        items.append(
            ContextCandidate(
                f"evidence:{source_id}:{entry.citation_id}",
                "evidence",
                source_id,
                rank,
                entry,
                version=version,
            )
        )
    return ProviderResult(
        {READING_EVIDENCE: table},
        tuple(items),
        "partial_recall" if table.failed_sources else None,
    )


async def provide_previous_chapter(
    sources: ReadingSources, store: ProviderInputs
) -> ProviderResult:
    history = store.read(READING_HISTORY)
    scope = sources.scope
    candidate = None
    if history and scope is not None:
        previous = history[-1]
        paths = {
            citation.heading_path
            for citation in previous.citation_check.citations
            if isinstance(citation, Citation)
            and citation.book_id == scope.book_id
            and citation.index_version == scope.index_version
        }
        if len(paths) == 1:
            (path,) = paths
            if (
                path
                and all(part.strip() for part in path)
                and sum(map(len, path)) <= MAX_CHAPTER_PATH_CHARS
            ):
                turn_id = str(previous.turn_id)
                candidate = ContextCandidate(
                    f"previous-chapter:{turn_id}",
                    "previous_citation_chapter",
                    turn_id,
                    0,
                    path,
                )
    return ProviderResult(
        {PREVIOUS_CHAPTER: candidate}, (candidate,) if candidate else ()
    )


async def provide_visible_evidence(
    sources: ReadingSources, store: ProviderInputs
) -> ProviderResult:
    table = store.read(READING_EVIDENCE)
    visible = select_items_that_fit(
        table.entries, capacity=8000, size=lambda entry: len(entry.text)
    )
    return ProviderResult(
        {VISIBLE_EVIDENCE: visible},
        reason="evidence_over_limit" if table.entries and not visible else None,
    )


def missing_evidence(sources: ReadingSources, store: ProviderInputs) -> str | None:
    return None if _available_evidence(sources, store) else "no_visible_evidence"


def _available_evidence(
    sources: ReadingSources, store: ProviderInputs
) -> tuple[ReadingCitation, ...]:
    return (
        store.read(READING_EVIDENCE).entries
        if sources.token_selection
        else store.read(VISIBLE_EVIDENCE)
    )


def skip_memory(sources: ReadingSources, store: ProviderInputs) -> str | None:
    if sources.memory is None:
        return "memory_disabled"
    visible = _available_evidence(sources, store)
    if not visible:
        return "no_visible_evidence"
    return "index_version_unknown" if _book_snapshot(visible) is None else None


def _book_snapshot(entries: tuple[ReadingCitation, ...]) -> Citation | None:
    return next(
        (
            entry
            for entry in entries
            if isinstance(entry, Citation) and entry.index_version is not None
        ),
        None,
    )


def reading_policy(config: dict | None = None) -> dict[str, str]:
    config = config if isinstance(config, dict) else {}
    return {
        key: config[key] if config.get(key) in choices else default
        for key, (default, choices) in _POLICY.items()
    }


async def provide_reading_policy(
    sources: ReadingSources, store: ProviderInputs
) -> ProviderResult:
    config = await sources.load_policy() if sources.load_policy is not None else None
    return ProviderResult({READING_POLICY: reading_policy(config)})


async def provide_reading_memory(
    sources: ReadingSources, store: ProviderInputs
) -> ProviderResult:
    snapshot = _book_snapshot(_available_evidence(sources, store))
    assert (
        sources.memory is not None
        and snapshot is not None
        and snapshot.index_version is not None
    )
    summary = await sources.memory.read_summary(
        sources.history,
        book_id=snapshot.book_id,
        index_version=snapshot.index_version,
    )
    items = []
    if summary:
        source_id = str(sources.scope.session_id) if sources.scope else snapshot.book_id
        items.append(
            ContextCandidate(f"memory:{source_id}", "memory", source_id, 0, summary)
        )
    return ProviderResult(
        {READING_SUMMARY: summary},
        tuple(items),
        None if summary else "summary_missing_or_stale",
    )
