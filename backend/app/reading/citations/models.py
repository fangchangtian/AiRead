from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from app.books.models import ReadingAnchor


class Snapshot(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")


class Evidence(Snapshot):
    citation_id: str = Field(pattern=r"^ref-[0-9a-f]{24}$")
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    text_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class Citation(Snapshot):
    number: int = Field(gt=0)
    precision: Literal["excerpt", "passage"]
    anchor: ReadingAnchor
    text: str
    page_start: int | None
    page_end: int | None
    heading_path: list[str]
    # Offsets of the opening brackets in the delivered answer, in code points.
    offsets: list[int]
