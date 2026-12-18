from collections.abc import Iterable, Sequence

from ai_read_harness.context.compressor.base import ExtractiveSummary, SummaryTurn
from ai_read_harness.context.compressor.strategies.extractive import extract_summary
from ai_read_harness.context.compressor.validator import summary_matches_prefix


def summarize_prefix(
    prefix: Sequence[SummaryTurn],
    cached: Iterable[ExtractiveSummary],
) -> ExtractiveSummary | None:
    """Reuse an eligible saved summary or rebuild it with the extractive strategy."""
    summary = next(
        (item for item in cached if summary_matches_prefix(item, prefix)), None
    )
    return summary if summary is not None else extract_summary(prefix)
