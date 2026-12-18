from collections.abc import Sequence

from ai_read_harness.context.compressor.base import ExtractiveSummary, SummaryTurn


def summary_matches_prefix(
    summary: ExtractiveSummary, prefix: Sequence[SummaryTurn]
) -> bool:
    end = summary.covered_turn_count
    if end > len(prefix) or prefix[end - 1][0] != summary.covered_through_turn_id:
        return False
    questions = dict(prefix[:end])
    return all(
        item.text in questions.get(item.turn_id, "") for item in summary.excerpts
    )
