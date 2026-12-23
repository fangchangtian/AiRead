from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from app.shared.exceptions import ApplicationError
from app.books.models import ReadingAnchor


class Missing(ApplicationError):
    status_code = 404
    code = "NOTE_UNAVAILABLE"
    message = "笔记、草稿或来源不可用"


class Conflict(ApplicationError):
    status_code = 409
    code = "NOTE_CONFLICT"
    message = "内容已变更或在回收站中，请刷新后重试"


class Invalid(ApplicationError):
    status_code = 422
    code = "INVALID_NOTE"
    message = "笔记来源、内容或阅读范围无效"


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


Id = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
Title = Annotated[str, Field(pattern=r"\S", min_length=1, max_length=200)]
Kind = Literal["turn", "excerpt", "personal"]


class Fields(Record):
    title: str = Field(default="", max_length=200)
    comment: str = Field(default="", max_length=16000)
    tags: list[Annotated[str, Field(pattern=r"\S", min_length=1, max_length=64)]] = (
        Field(default_factory=list, max_length=40)
    )
    body: str = Field(default="", max_length=100000)


class Note(Fields):
    kind: Kind
    session_id: Id | None = None
    turn_id: Id | None = None
    anchor: ReadingAnchor | None = None

    @model_validator(mode="after")
    def valid(self):
        if self.kind != "personal" and self.body:
            raise ValueError("Only personal notes have editable bodies")
        if (
            bool(self.session_id),
            bool(self.turn_id),
            bool(self.anchor),
            bool(self.body.strip()),
        ) != {
            "turn": (True, True, False, False),
            "excerpt": (False, False, True, False),
            "personal": (False, False, False, True),
        }[self.kind]:
            raise ValueError("Inconsistent note source")
        return self


class Edit(Record):
    revision: int = Field(ge=1)
    title: str | None = Field(default=None, max_length=200)
    comment: str | None = Field(default=None, max_length=16000)
    tags: list[str] | None = None
    body: str | None = Field(default=None, max_length=100000)


class TextBlock(Record):
    kind: Literal["text"]
    text: str = Field(min_length=1, max_length=100000)


class NoteBlock(Record):
    kind: Literal["note"]
    note_id: Id
    block_id: Id | None = None
    sync: bool = False


class Chapter(Record):
    title: Title
    blocks: list[TextBlock | NoteBlock] = Field(max_length=500)


class Draft(Record):
    title: Title
    description: str = Field(default="", max_length=4000)
    chapters: list[Chapter] = Field(max_length=100)
