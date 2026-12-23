from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.books.models import ReadingAnchor
from .citations.models import Citation
from app.shared.exceptions import ApplicationError


class ReadingMissing(ApplicationError):
    status_code = 404
    code = "READING_NOT_FOUND"
    message = "会话或轮次不存在"


class InvalidReading(ApplicationError):
    status_code = 422
    code = "INVALID_READING"
    message = "阅读请求或原文位置无效"


class SessionConflict(ApplicationError):
    status_code = 409
    code = "SESSION_CONFLICT"
    message = "相同请求键已用于其他会话操作"


class Record(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")


Text = Annotated[str, Field(pattern=r"\S", max_length=32000)]
Id = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]


class Highlight(Record):
    anchor: ReadingAnchor
    comment: str = Field(default="", max_length=16000)


class SessionEdit(Record):
    title: str | None = Field(default=None, pattern=r"\S", max_length=120)
    archived: bool | None = None


class NewSession(Record):
    book_id: Id


class WebSource(Record):
    title: str
    url: str


class WebResult(WebSource):
    snippet: str


class Question(Record):
    web_query: str | None = Field(
        default=None, min_length=1, max_length=256, exclude_if=lambda v: v is None
    )
    key_generation: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{32}$", exclude_if=lambda v: v is None
    )
    session_id: Id
    question: Text
    version_id: Id
    position: ReadingAnchor | None = None
    selection: ReadingAnchor | None = None
    note_ids: list[Id] = Field(default_factory=list, max_length=5)
    reading_scope: Literal["FULL_BOOK", "UP_TO_POSITION"] = "FULL_BOOK"

    @property
    def readable_end(self) -> int | None:
        if self.reading_scope == "UP_TO_POSITION" and self.position:
            return self.position.start
        return None

    @model_validator(mode="after")
    def check(self) -> Self:
        if self.web_query is not None and (
            self.reading_scope != "FULL_BOOK"
            or not self.web_query.strip()
            or "\0" in self.web_query
        ):
            raise ValueError("Invalid web search")
        if len(set(self.note_ids)) != len(self.note_ids) or "\0" in self.question:
            raise ValueError("Invalid question")
        if self.position and self.position.start != self.position.end:
            raise ValueError("Expected a cursor")
        if self.selection and self.selection.start == self.selection.end:
            raise ValueError("Empty selection")
        if self.reading_scope == "UP_TO_POSITION":
            if not self.position or (
                self.selection and self.selection.end > self.position.start
            ):
                raise ValueError("Expected a cursor covering the selection")
        return self


class Branch(Record):
    turn_id: Id
    mode: Literal["fork", "regenerate", "edit"] = "fork"
    question: Text | None = None

    @model_validator(mode="after")
    def check(self) -> Self:
        if (self.mode == "edit") != (self.question is not None) or (
            self.question and "\0" in self.question
        ):
            raise ValueError("Only editing requires a replacement question")
        return self


class ReadingSession(Record):
    session_id: str
    book_id: str
    parent_session_id: str | None
    fork_turn_id: str | None
    created_at: AwareDatetime
    title: str = ""
    archived: bool = False


class BranchResult(Record):
    session: ReadingSession
    draft: Question | None


class ReadingTurn(Question):
    web_used: bool | None = Field(default=None, exclude_if=lambda v: v is None)
    web_sources: list[WebSource] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    web_queries: list[str] | None = Field(default=None, exclude_if=lambda v: v is None)
    note_revisions: dict[str, int] = Field(default_factory=dict)
    turn_id: str
    task_id: str
    answer: str
    delivered_at: AwareDatetime
    citations: list[Citation] = Field(default_factory=list)
    citation_warnings: list[str] = Field(default_factory=list)


class ReadingProgress(Record):
    position: ReadingAnchor
    updated_at: AwareDatetime


class SelectedNote(Record):
    note_id: Id
    revision: int = Field(ge=1)
    text: str = Field(min_length=1)


class ReadingInput(Record):
    web_results: list[WebResult] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    user_id: str
    book_id: str
    request: Question
    history: list[ReadingTurn]
    notes: list[SelectedNote] = Field(default_factory=list)
    memories: list[ReadingTurn] = Field(default_factory=list, max_length=4)

    @model_validator(mode="after")
    def selected(self):
        if self.memories and len(
            {t.turn_id for t in self.history + self.memories}
        ) != len(self.history) + len(self.memories):
            raise ValueError("Repeated history")
        if self.request.note_ids != [n.note_id for n in self.notes]:
            raise ValueError("Inconsistent note snapshot")
        return self
