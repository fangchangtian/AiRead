from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from app.gateway.http import ApiResponse, get_request_id
from app.gateway.routers.reading import Service, UserId
from app.gateway.schemas.reading import TurnResponse
from app.modules.notes.repository import MissingNote, Notes
from app.modules.notes.search import lookup
from app.modules.reading.citations import resolve_citation
from app.modules.reading.service import ReadingTurn
from app.modules.reading.state import CompletedTurn

router = APIRouter(prefix="/api/v1/books/{book_id}/notes", tags=["notes"])


class Source(BaseModel):
    session_id: UUID
    turn_id: UUID


class Edit(BaseModel):
    comment: str = Field(max_length=10000)


class Outline(BaseModel):
    topics: dict[UUID, str] = Field(min_length=1)


def response(request, data):
    return ApiResponse(request_id=get_request_id(request), data=data)


@router.post("")
async def save(request: Request, book_id: str, user: UserId, service: Service, body: Source):
    origin, turn = await service.note_source(user, book_id, body.session_id, body.turn_id)
    chat = getattr(request.app.state, "reading_chat", None)
    return response(request, await Notes(user, book_id).save(origin, turn, chat))


def present(row, version):
    turn = CompletedTurn.model_validate(row.snapshot)
    resolved = tuple(resolve_citation(c, version) for c in turn.citation_check.citations)
    return dict(
        id=row.id,
        turn=TurnResponse.from_turn(ReadingTurn(turn, resolved)),
        comment=row.comment,
        state=row.state,
        units=row.units,
        session_id=row.session_id,
        candidate_count=len(turn.candidates) if turn.candidates is not None else None,
        created_at=row.created_at,
    )


@router.get("")
async def browse(
    request: Request,
    book_id: str,
    user: UserId,
    service: Service,
    query: str = Query("", max_length=2000),
    mode: Literal["question", "answer", "both"] = "both",
    limit: int = Query(10, ge=1, le=100),
):
    version = await service.note_version(user, book_id)
    store = Notes(user, book_id)
    rows = await store.read()
    hits, failed = [], []
    if query.strip():
        hits, failed = await lookup(user, book_id, rows, query, mode, limit)
        revisions = {row.id: row.revision for row in rows}
        rows = await store.read()
        active = {
            unit["id"]
            for row in rows
            if row.state == "ready" and revisions.get(row.id) == row.revision
            for unit in row.units
        }
        hits = [hit for hit in hits if hit["id"] in active]
    return response(
        request,
        dict(
            notes=[present(row, version) for row in rows],
            hits=hits,
            failed=failed,
            chapters=await store.draft(),
        ),
    )


@router.patch("/{key}")
async def update(request: Request, book_id: str, user: UserId, key: UUID, body: Edit):
    await Notes(user, book_id).change(key, body.comment)
    return response(request, key)


@router.delete("/{key}")
async def delete(request: Request, book_id: str, user: UserId, key: UUID):
    await Notes(user, book_id).change(key)
    return response(request, key)


@router.post("/rebuild")
async def rebuild(request: Request, book_id: str, user: UserId):
    await Notes(user, book_id).rebuild()
    return response(request, True)


@router.post("/draft")
async def draft(request: Request, book_id: str, user: UserId, service: Service, body: Outline):
    version = await service.note_version(user, book_id)
    store = Notes(user, book_id)
    rows = [row for row in await store.read() if row.id in body.topics]
    if len(rows) != len(body.topics):
        raise MissingNote()
    groups = {}
    for row in rows:
        title = body.topics[row.id].strip()[:200] or "未归类"
        groups.setdefault(title, []).append(row)
    chapters = []
    for title, group in groups.items():
        hits, failed = ([], [])
        if len(groups) > 1 and title != "未归类":
            hits, failed = await lookup(user, book_id, rows, title, restrict=True)
        related = {hit["id"] for hit in hits}
        items = []
        for row in group:
            view = present(row, version)
            for unit in row.units:
                verified = [
                    c.citation_id
                    for c in view["turn"].citations
                    if c.citation_id in unit["citations"] and c.location in ("page", "passage")
                ]
                items.append(dict(note_id=str(row.id), unit_id=unit["id"], citations=verified))
                related.discard(unit["id"])
        chapters.append(dict(title=title, items=items, related=sorted(related), failed=failed))
    saved = await store.draft(chapters, {row.id: row.comment for row in rows})
    return response(request, saved)
