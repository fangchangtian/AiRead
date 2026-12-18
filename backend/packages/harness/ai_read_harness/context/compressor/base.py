from typing import Literal

from pydantic import Field, PositiveInt

from ai_read_harness.contracts import Contract, Identifier

SUMMARY_SOURCE_LIMIT = 64
EXCERPTS_PER_KIND = 2
EXCERPT_LENGTH = 80
SummaryKind = Literal["topic", "constraint", "open_question"]
SummaryTurn = tuple[str, str]  # Committed turn ID and the source question.


class SummaryExcerpt(Contract):
    kind: SummaryKind
    turn_id: Identifier
    text: str = Field(min_length=1, max_length=EXCERPT_LENGTH)


class ExtractiveSummary(Contract):
    """Versioned, rebuildable summary of a prefix of committed reading turns."""

    schema_version: Literal[1] = 1
    covered_turn_count: PositiveInt
    covered_through_turn_id: Identifier
    excerpts: tuple[SummaryExcerpt, ...] = Field(
        min_length=1, max_length=3 * EXCERPTS_PER_KIND
    )
