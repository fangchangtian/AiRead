from typing import Self
from pydantic import BaseModel, ConfigDict, Field, model_validator
from app.shared.exceptions import ApplicationError


class InvalidBook(ApplicationError):
    status_code = 422
    code = "INVALID_BOOK"
    message = "文件或阅读范围无效"


class MissingBook(ApplicationError):
    status_code = 404
    code = "BOOK_NOT_FOUND"
    message = "书籍或版本不存在"


class NotReady(ApplicationError):
    status_code = 409
    code = "BOOK_NOT_READY"
    message = "书籍尚未完成入库"


class Record(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")


class Book(Record):
    book_id: str
    filename: str
    title: str
    format: str
    version_id: str | None
    index_id: str | None


class ReadingAnchor(Record):
    """Unicode code point offsets into the canonical text, end exclusive."""

    book_id: str = Field(min_length=1)
    version_id: str = Field(min_length=1)
    start: int = Field(ge=0)
    end: int = Field(ge=0)

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.end < self.start:
            raise ValueError("Inverted range")
        return self


class Chapter(Record):
    level: int = Field(ge=1)
    title: str
    start: int = Field(ge=0)


class BookVersion(Record):
    book_id: str
    version_id: str
    length: int
    pages: list[int]
    chapters: list[Chapter]


class Passage(Record):
    anchor: ReadingAnchor
    text: str
    page: int | None
    headings: list[str]


class Hit(Passage):
    index_id: str
    keyword_rank: int | None
    vector_rank: int | None
