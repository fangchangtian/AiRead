from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from app.infra.retrieval.keyword import normalize_query
from app.modules.books.schemas import document_revision
from app.modules.reading.citations import BookLocationStatus, WebCitation
from app.modules.reading.position import ReadingAnchor
from app.modules.reading.repository import ReadingSession
from app.modules.reading.service import ReadingTurn


class SessionResponse(BaseModel):
    session_id: UUID
    book_id: str
    created_at: datetime
    title: str | None = None
    archived_at: datetime | None = None
    parent_session_id: UUID | None = Field(default=None, exclude_if=lambda value: value is None)
    fork_turn_id: UUID | None = Field(default=None, exclude_if=lambda value: value is None)

    @classmethod
    def from_session(cls, session: ReadingSession) -> "SessionResponse":
        return cls(
            session_id=session.id, book_id=session.book_id, created_at=session.created_at,
            title=session.title, archived_at=session.archived_at,
            parent_session_id=session.parent_session_id, fork_turn_id=session.fork_turn_id,
        )


class SessionPage(BaseModel):
    items: list[SessionResponse]
    next_offset: int | None


class SessionUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)] | None = None
    archived: bool | None = Field(default=None, strict=True)

    @model_validator(mode="after")
    def validate_changes(self) -> "SessionUpdateRequest":
        if self.title is None and self.archived is None:
            raise ValueError("请提供会话名称或归档状态")
        if self.title is not None and "\x00" in self.title:
            raise ValueError("会话名称包含无效字符")
        return self


class BranchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fork_turn_id: UUID


class TurnRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    turn_id: UUID
    question: str
    reading_anchor: ReadingAnchor | None = None

    @field_validator("question")
    @classmethod
    def validate_question(cls, value: str) -> str:
        normalize_query(value)
        return value


class CitationResponse(BaseModel):
    citation_id: str
    book_id: str
    ord: int
    text: str
    heading_path: tuple[str, ...]
    page_start: int | None
    page_end: int | None
    char_start: int
    char_end: int
    location: BookLocationStatus
    document_revision: str | None = None


class WebCitationResponse(WebCitation):
    location: Literal["web"] = "web"


class TurnResponse(BaseModel):
    turn_id: UUID
    question: str
    answer: str
    answer_format: Literal["markdown"] | None = Field(default=None, exclude_if=lambda value: value is None)
    status: Literal["answered", "insufficient_evidence"]
    citations: list[WebCitationResponse | CitationResponse]

    @classmethod
    def from_turn(cls, turn: ReadingTurn) -> "TurnResponse":
        citations = []
        for item in turn.citations:
            if isinstance(item.citation, WebCitation):
                citations.append(WebCitationResponse(**item.citation.model_dump()))
                continue
            version = item.citation.index_version
            citations.append(CitationResponse(
                **item.citation.model_dump(exclude={"index_version"}),
                location=item.location,
                document_revision=document_revision(version) if version else None,
            ))
        return cls(
            turn_id=turn.completed.turn_id,
            question=turn.completed.question,
            answer=turn.completed.answer,
            answer_format=turn.completed.answer_format,
            status="answered" if turn.citations else "insufficient_evidence",
            citations=citations,
        )
