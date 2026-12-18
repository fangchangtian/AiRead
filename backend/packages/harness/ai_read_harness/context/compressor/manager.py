from collections.abc import Callable, Iterable
from typing import TypeVar

from ai_read_harness.context.compressor.base import ExtractiveSummary, SummaryTurn
from ai_read_harness.context.compressor.strategies.sliding_window import split_recent
from ai_read_harness.context.compressor.strategies.summarization import summarize_prefix
from ai_read_harness.context.compressor.trigger import should_summarize_history
from ai_read_harness.context.selector.reading import ReadingSelection

T = TypeVar("T")


def prepare_history_summary(
    selection: ReadingSelection,
    history: tuple[T, ...],
    *,
    recent_turns: int,
    source: Callable[[T], SummaryTurn],
    cached: Iterable[ExtractiveSummary],
) -> ExtractiveSummary | None:
    if not should_summarize_history(
        selection, history_size=len(history), recent_turns=recent_turns
    ):
        return None
    prefix, _ = split_recent(history, keep=recent_turns)
    return summarize_prefix(tuple(map(source, prefix)), cached)
