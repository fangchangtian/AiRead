from dataclasses import dataclass, field
from .preview import Preview
from typing import Protocol

from app.books.models import ReadingAnchor
from app.books.service import Library

from .models import (
    ReadingSession,
    ReadingTurn,
    ReadingProgress,
    Question,
    Branch,
    BranchResult,
    InvalidReading,
    ReadingMissing,
)


class Sessions(Protocol):
    async def create(
        self, user, key, book_id, parent, cut, command
    ) -> ReadingSession: ...
    async def get(self, user, session_id) -> ReadingSession: ...
    async def list_sessions(self, user, book_id) -> list[ReadingSession]: ...
    async def edit(self, user, session_id, edit) -> ReadingSession: ...
    async def marks(self, user, book, version) -> list[dict]: ...
    async def highlight(self, user, mark) -> str: ...
    async def remove_mark(self, user, key) -> None: ...
    async def queue(self, user, session_id) -> list[dict]: ...
    async def history(self, user, session_id) -> list[ReadingTurn]: ...
    async def progress(self, user, book_id) -> ReadingProgress | None: ...
    async def save_progress(self, user, anchor) -> ReadingProgress: ...


class NoteReader(Protocol):
    async def frozen(self, user, book, task_id, ids) -> list[dict]: ...
    async def check(self, user, book, ids) -> None: ...


@dataclass(frozen=True)
class ReadingService:
    sessions: Sessions
    books: Library
    notes: NoteReader | None = None
    previews: dict[tuple[str, str], Preview] = field(
        default_factory=dict, compare=False, repr=False
    )

    async def create(self, user, key, book_id):
        await self.books.store.get(user, book_id)
        return await self.sessions.create(
            user, key, book_id, None, None, {"book_id": book_id}
        )

    async def branch(self, user, key, parent, request: Branch):
        session = await self.sessions.get(user, parent)
        turns = await self.sessions.history(user, parent)
        for i, target in enumerate(turns):
            if target.turn_id == request.turn_id:
                break
        else:
            raise ReadingMissing()
        replay = request.mode != "fork"
        cut = (turns[i - 1].turn_id if i else None) if replay else target.turn_id
        child = await self.sessions.create(
            user,
            key,
            session.book_id,
            parent,
            cut,
            {"parent": parent, **request.model_dump()},
        )
        draft = None
        if replay:
            draft = Question(
                session_id=child.session_id,
                question=request.question or target.question,
                reading_scope=target.reading_scope,
                position=target.position,
                selection=target.selection,
                version_id=target.version_id,
                note_ids=target.note_ids,
            )
        return BranchResult(session=child, draft=draft)

    async def authorize(self, user, request: Question):
        session = await self.sessions.get(user, request.session_id)
        length = await self.books.store.published_length(
            user, session.book_id, request.version_id
        )
        for anchor in (request.position, request.selection):
            if anchor and (
                anchor.book_id != session.book_id
                or anchor.version_id != request.version_id
                or anchor.end > length
            ):
                raise InvalidReading()
        return session

    async def save_progress(self, user, book_id, anchor: ReadingAnchor):
        if anchor.book_id != book_id or anchor.start != anchor.end:
            raise InvalidReading()
        length = await self.books.store.published_length(
            user, book_id, anchor.version_id
        )
        if anchor.end > length:
            raise InvalidReading()
        return await self.sessions.save_progress(user, anchor)
