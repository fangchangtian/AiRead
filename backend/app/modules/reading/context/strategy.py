import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from time import perf_counter
from typing import Literal, cast

from ai_read_harness.context.compressor.base import ExtractiveSummary
from ai_read_harness.context.compressor.manager import prepare_history_summary
from ai_read_harness.context.compressor.strategies.sliding_window import split_recent
from ai_read_harness.context.compressor.strategies.truncation import (
    clip_recent_dialogue,
)
from ai_read_harness.context.compressor.trigger import should_summarize_history
from ai_read_harness.context.compressor.validator import summary_matches_prefix
from ai_read_harness.context.contracts import ContextCandidate
from ai_read_harness.context.providers import (
    CollectionResult,
    ContextCollector,
    ContextKey,
    ProviderSpec,
)
from ai_read_harness.context.selector import (
    history_priority,
    select_candidates,
    selection_counts,
)
from ai_read_harness.context.selector.reading import ReadingSelection
from ai_read_harness.models import InputTokenCount

from app.core.exceptions import DependencyUnavailable
from app.core.logging import get_logger
from app.modules.reading.citations import EvidenceTable, ReadingCitation
from app.modules.reading.context.construction.builder import (
    ReadingAnswerContext,
    render_reading_payload,
    render_selected_context,
)
from app.modules.reading.context.providers import (
    PREVIOUS_CHAPTER,
    READING_EVIDENCE,
    READING_HISTORY,
    READING_POLICY,
    READING_SUMMARY,
    VISIBLE_EVIDENCE,
    LoadPolicy,
    ReadingSources,
    missing_evidence,
    provide_previous_chapter,
    provide_reading_evidence,
    provide_reading_history,
    provide_reading_memory,
    provide_reading_policy,
    provide_visible_evidence,
    reading_policy,
    reading_scope,
    reading_turn_candidate,
    skip_memory,
)
from app.modules.reading.contracts import (
    ANSWER_OUTPUT_TOKENS,
    REWRITE_OUTPUT_TOKENS,
    History,
    ReadingModelInvalidOutput,
)
from app.modules.reading.memory.policy import RECENT_TURNS, coverage, summary_source
from app.modules.reading.memory.service import ReadingMemoryReader
from app.modules.reading.position import ReadingPosition
from app.modules.reading.state import CompletedTurn

logger = get_logger(__name__)
READING_SELECTION_VERSION = "reading-context-v4"


@dataclass(frozen=True, slots=True)
class ReadingSelectionBudget:
    limit: int
    count: Callable[[str], int]
    shares: tuple[int, int, int] = (60, 30, 10)
    measure: Callable[[str], InputTokenCount] | None = None


def reading_collection_plan(
    sources: ReadingSources,
) -> tuple[ProviderSpec[ReadingSources], ...]:
    history = ProviderSpec("history", provide_reading_history, (READING_HISTORY,))
    if sources.stage == "rewrite":
        return (history,)
    evidence_key = READING_EVIDENCE if sources.token_selection else VISIBLE_EVIDENCE
    visible = (
        ()
        if sources.token_selection
        else (
            ProviderSpec(
                "visible_evidence",
                provide_visible_evidence,
                (VISIBLE_EVIDENCE,),
                inputs=(READING_EVIDENCE,),
            ),
        )
    )
    return (
        history,
        ProviderSpec("rag", provide_reading_evidence, (READING_EVIDENCE,)),
        *visible,
        ProviderSpec(
            "previous_chapter",
            provide_previous_chapter,
            (PREVIOUS_CHAPTER,),
            inputs=(READING_HISTORY, evidence_key),
            required=False,
            skip_if=missing_evidence,
        ),
        ProviderSpec(
            "policy",
            provide_reading_policy,
            (READING_POLICY,),
            inputs=(evidence_key,),
            required=False,
            timeout_seconds=2,
            skip_if=missing_evidence,
            recoverable_errors=(DependencyUnavailable,),
        ),
        ProviderSpec(
            "memory",
            provide_reading_memory,
            (READING_SUMMARY,),
            inputs=(evidence_key,),
            required=False,
            timeout_seconds=2,
            skip_if=skip_memory,
            recoverable_errors=(DependencyUnavailable,),
        ),
    )


async def _collect_reading(
    sources: ReadingSources, required_outputs: tuple[ContextKey, ...]
) -> CollectionResult:
    scope = sources.scope
    plan = reading_collection_plan(sources)
    collector = ContextCollector(plan)
    result = await collector.collect(
        sources,
        exports=tuple(collector.keys),
        required_outputs=required_outputs,
        deadline=scope.deadline if scope else None,
        ensure_active=scope.ensure_active if scope else None,
    )
    for report in result.reports:
        logger.info(
            "context_provider",
            phase=sources.stage,
            provider=report.name,
            status=report.status,
            reason=report.reason,
            elapsed_ms=report.elapsed_ms,
            count=report.count,
        )
    return result


def _history_payload(
    history: History, *, covered_turns: int | None = None
) -> list[dict[str, str]]:
    recent = (
        split_recent(history, keep=RECENT_TURNS)[1]
        if covered_turns is None
        else history[covered_turns:]
    )
    return clip_recent_dialogue(
        [(turn.question, turn.answer) for turn in recent], max_chars=3000
    )


def _turn_text(item: ContextCandidate) -> str:
    turn = cast(CompletedTurn, item.payload)
    return f"{turn.question}\n{turn.answer}"


def _log_selection(stage: str, result: ReadingSelection, **extra: int) -> None:
    scope = reading_scope.get()
    logger.info(
        "reading_context_selected",
        phase=stage,
        run_id=scope.run_id if scope else None,
        strategy_version=READING_SELECTION_VERSION,
        selected_count=len(result.selected),
        input_tokens=result.input_tokens,
        omitted=selection_counts(result),
        **extra,
    )


def _select_reading_context(
    stage: Literal["rewrite", "generate"],
    base: dict,
    turns: tuple[ContextCandidate, ...],
    history: History,
    summaries: tuple[ContextCandidate, ...],
    budget: ReadingSelectionBudget,
    *,
    evidence: tuple[ContextCandidate, ...] = (),
    duplicates: tuple[tuple[str, str], ...] = (),
    persistent_memory: bool = False,
    chapter: ContextCandidate | None = None,
    position: ReadingPosition | None = None,
) -> ReadingSelection:
    started = perf_counter()
    generate = stage == "generate"
    render = partial(render_selected_context, base, position=position)

    def select(
        raw: tuple[ContextCandidate, ...], memory: tuple[ContextCandidate, ...]
    ) -> ReadingSelection:
        sections = (evidence, raw, memory) if generate else (raw, memory)
        return select_candidates(
            sections,
            limit=budget.limit,
            count=lambda items: budget.count(render(items)),
            shares=budget.shares if generate else (),
            evidence_floor=generate,
        )

    legacy_summary = tuple(item for item in summaries if isinstance(item.payload, str))
    result = select(turns, legacy_summary)
    uncompressed = None
    if not legacy_summary:
        if persistent_memory:
            summary = None
            if should_summarize_history(
                result, history_size=len(history), recent_turns=RECENT_TURNS
            ):
                summary = next(
                    (
                        item.payload
                        for item in summaries
                        if isinstance(item.payload, ExtractiveSummary)
                    ),
                    None,
                )
        else:
            summary = prepare_history_summary(
                result,
                history,
                recent_turns=RECENT_TURNS,
                source=summary_source,
                cached=(),
            )
        if summary is not None:
            included = ContextCandidate(
                "reading:extractive-summary",
                "memory",
                summary.covered_through_turn_id,
                0,
                summary,
            )
            covered, recent = [], []
            for item in turns:
                (covered if item.order < summary.covered_turn_count else recent).append(
                    item
                )
            trial = select(tuple(recent), (included,))
            if included in trial.selected:
                source_ids = {item.turn_id for item in summary.excerpts}
                expanded = tuple(
                    reading_turn_candidate(turn, order)
                    for order, turn in enumerate(history[: summary.covered_turn_count])
                    if str(turn.turn_id) in source_ids
                )
                retained = tuple(item for item in trial.selected if item != included)
                raw_cost = budget.count(render((*retained, *expanded)))
                if raw_cost > trial.input_tokens and all(
                    item in retained
                    for item in result.selected
                    if item.kind == "reading_turn"
                    and item.order >= summary.covered_turn_count
                ):
                    result = replace(
                        trial,
                        input_tokens_before_compression=raw_cost,
                        omitted=(
                            *trial.omitted,
                            *(
                                (item.candidate_id, "covered_by_summary")
                                for item in covered
                            ),
                        ),
                    )
                    uncompressed = (*retained, *expanded)
    # Spend only capacity left after evidence, dialogue and summary selection.
    if chapter is not None and result.required_fits and result.has_evidence:
        selected = (*result.selected, chapter)
        cost = budget.count(render(selected))
        if cost <= budget.limit:
            raw_cost = (
                budget.count(render((*uncompressed, chapter))) if uncompressed else None
            )
            result = replace(
                result,
                selected=selected,
                input_tokens=cost,
                input_tokens_before_compression=raw_cost,
            )
        else:
            result = replace(
                result, omitted=(*result.omitted, (chapter.candidate_id, "over_budget"))
            )
    logged = replace(result, omitted=(*result.omitted, *duplicates))
    precision = (
        budget.measure(render(result.selected)).precision
        if budget.measure and result.input_tokens_before_compression is not None
        else None
    )
    _log_selection(
        stage,
        logged,
        input_tokens_before_compression=result.input_tokens_before_compression,
        precision=precision,
        elapsed_ms=(perf_counter() - started) * 1000,
    )
    return result


async def prepare_rewrite_context(
    question: str,
    history: History,
    budget: ReadingSelectionBudget | None = None,
) -> str:
    store = await _collect_reading(
        ReadingSources(
            "rewrite",
            question,
            REWRITE_OUTPUT_TOKENS,
            history,
            reading_scope.get(),
            token_selection=budget is not None,
        ),
        (READING_HISTORY,),
    )
    if budget is None:
        return render_reading_payload(
            {"question": question}, _history_payload(store.read(READING_HISTORY))
        )
    candidates = store.candidates
    turns = history_priority(
        (item for item in candidates if item.kind == "reading_turn"),
        question,
        _turn_text,
    )
    summary = tuple(item for item in candidates if item.kind == "memory")
    base = {"question": question}
    result = _select_reading_context("rewrite", base, turns, history, summary, budget)
    if not result.required_fits:
        raise ReadingModelInvalidOutput()
    return render_selected_context(base, result.selected)


def _token_answer(
    store: CollectionResult,
    table: EvidenceTable,
    question: str,
    history: History,
    budget: ReadingSelectionBudget,
    *,
    persistent_memory: bool,
    position: ReadingPosition | None,
) -> ReadingAnswerContext | None:
    if not table.entries:
        logger.info("reading_context_no_evidence", reason="empty_recall")
        return None
    candidates = store.candidates
    ranked = sorted(
        (item for item in candidates if item.kind == "evidence"),
        key=lambda item: (item.order, item.candidate_id),
    )
    by_source = {}
    duplicates = []
    for item in ranked:
        key = (item.source_id, item.version)
        if key in by_source:
            duplicates.append((item.candidate_id, "duplicate_source"))
        else:
            by_source[key] = item
    policy = (
        store.read(READING_POLICY) if store.has(READING_POLICY) else reading_policy()
    )
    base = {"policy": policy, "question": question.strip()}
    turns = tuple(
        sorted(
            (item for item in candidates if item.kind == "reading_turn"),
            key=lambda item: (-item.order, item.candidate_id),
        )
    )
    summaries = tuple(item for item in candidates if item.kind == "memory")
    result = _select_reading_context(
        "generate",
        base,
        turns,
        history,
        summaries,
        budget,
        evidence=tuple(by_source.values()),
        duplicates=tuple(duplicates),
        persistent_memory=persistent_memory,
        chapter=store.read(PREVIOUS_CHAPTER),
        position=position,
    )
    if not result.required_fits:
        raise ReadingModelInvalidOutput()
    if not result.has_evidence:
        logger.info("reading_context_no_evidence", reason="evidence_over_budget")
        return None
    visible = tuple(
        cast(ReadingCitation, item.payload)
        for item in sorted(
            result.selected, key=lambda item: (item.order, item.candidate_id)
        )
        if item.kind == "evidence"
    )
    return ReadingAnswerContext(
        replace(table, entries=visible),
        render_selected_context(base, result.selected, position=position),
        any(item.kind == "memory" for item in result.selected),
        result.selected,
        position,
    )


def prepare_correction_context(
    context: ReadingAnswerContext, budget: ReadingSelectionBudget
) -> str:
    if budget.count(context.payload) <= budget.limit:
        return context.payload
    data = json.loads(context.payload)
    base = {"policy": data["policy"], "question": data["question"]}
    required = tuple(item for item in context.selected if item.kind == "evidence")
    history = tuple(
        sorted(
            (item for item in context.selected if item.kind == "reading_turn"),
            key=lambda item: (-item.order, item.candidate_id),
        )
    )
    summaries = tuple(item for item in context.selected if item.kind == "memory")
    result = select_candidates(
        (history, summaries),
        required=required,
        limit=budget.limit,
        count=lambda items: budget.count(
            render_selected_context(
                base,
                items,
                position=context.position,
            )
        ),
    )
    _log_selection("correct", result)
    if not result.required_fits:
        raise ReadingModelInvalidOutput()
    return render_selected_context(base, result.selected, position=context.position)


async def prepare_answer_context(
    question: str,
    history: History,
    evidence: EvidenceTable,
    load_policy: LoadPolicy,
    memory: ReadingMemoryReader | None,
    budget: ReadingSelectionBudget | None = None,
) -> ReadingAnswerContext | None:
    required = (READING_HISTORY, READING_EVIDENCE)
    scope = reading_scope.get()
    position = scope.position if scope is not None else None
    store = await _collect_reading(
        ReadingSources(
            "generate",
            question,
            ANSWER_OUTPUT_TOKENS,
            history,
            scope,
            evidence,
            load_policy,
            memory,
            token_selection=budget is not None,
        ),
        required if budget is not None else (*required, VISIBLE_EVIDENCE),
    )
    table = store.read(READING_EVIDENCE)
    if budget is not None:
        return _token_answer(
            store,
            table,
            question,
            history,
            budget,
            persistent_memory=memory is not None,
            position=position,
        )
    visible = store.read(VISIBLE_EVIDENCE)
    if not visible:
        return None

    summary = store.read(READING_SUMMARY) if store.has(READING_SUMMARY) else None
    if isinstance(summary, ExtractiveSummary):
        prefix = coverage(history)
        if not summary_matches_prefix(
            summary, tuple(map(summary_source, prefix[: summary.covered_turn_count]))
        ):
            summary = None
    base = {
        "policy": store.read(READING_POLICY)
        if store.has(READING_POLICY)
        else reading_policy(),
        "question": question.strip(),
    }
    dialogue = (
        _history_payload(history, covered_turns=summary.covered_turn_count)
        if isinstance(summary, ExtractiveSummary)
        else _history_payload(store.read(READING_HISTORY))
    )
    chapter = store.read(PREVIOUS_CHAPTER)
    if chapter is not None:
        base["previous_citation_chapter"] = chapter.payload
    payload = render_reading_payload(
        base, dialogue, evidence=visible, summary=summary, position=position
    )
    return ReadingAnswerContext(
        replace(table, entries=visible), payload, bool(summary), position=position
    )
