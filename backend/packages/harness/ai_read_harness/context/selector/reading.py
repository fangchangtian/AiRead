from dataclasses import dataclass

from ..contracts import ContextCandidate


@dataclass(frozen=True, slots=True)
class ReadingSelection:
    selected: tuple[ContextCandidate, ...]
    omitted: tuple[tuple[str, str], ...]
    input_tokens: int
    required_fits: bool
    has_evidence: bool = True
    input_tokens_before_compression: int | None = None

    @property
    def visible_sources(self) -> dict[str, str]:
        return {item.candidate_id: item.source_id for item in self.selected}
