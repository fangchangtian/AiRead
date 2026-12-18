from pydantic import HttpUrl, PositiveInt, model_validator

from ai_read_harness.contracts import Contract, NonblankText, NonnegativeInt
from ai_read_harness.models import ModelMessage


class CitationMetadata(Contract):
    heading_path: tuple[NonblankText, ...] = ()
    page_start: PositiveInt | None = None
    page_end: PositiveInt | None = None
    char_start: NonnegativeInt | None = None
    char_end: NonnegativeInt | None = None
    url: HttpUrl | None = None

    @model_validator(mode="after")
    def ranges(self):
        for start, end, offset in (
            (self.page_start, self.page_end, 0),
            (self.char_start, self.char_end, 1),
        ):
            if (start is None) != (end is None) or (
                start is not None and end < start + offset
            ):
                raise ValueError("Invalid citation range")
        return self


class ContextReference(Contract):
    source_id: NonblankText
    text: NonblankText
    title: NonblankText | None = None
    citation_id: NonblankText | None = None
    citation_metadata: CitationMetadata | None = None
    version: NonblankText | None = None


class InitialContext(Contract):
    history: tuple[ModelMessage, ...] = ()
    history_summary: NonblankText | None = None
    references: tuple[ContextReference, ...] = ()

    @model_validator(mode="after")
    def plain_history(self):
        if any(
            m.role not in ("user", "assistant")
            or m.tool_calls
            or not (m.content or "").strip()
            for m in self.history
        ):
            raise ValueError("Expected plain dialogue")
        return self
