from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field


class ReadingAnchor(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    book_id: str = Field(min_length=1, max_length=128)
    document_revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    ord: int = Field(ge=0, le=2**31 - 1)


@dataclass(frozen=True, slots=True)
class ReadingPosition:
    selected_ord: int
    following_ord: int | None = None
    overlap_chars: int = 0
