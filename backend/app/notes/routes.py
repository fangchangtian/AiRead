import asyncio
from typing import Annotated, Literal
from fastapi import APIRouter, Depends, Request, Response, Query
from pydantic import AwareDatetime
from app.shared.auth import get_current_user_id
from app.shared.exceptions import Unauthorized, DependencyUnavailable
from app.shared.http import ApiResponse
from app.shared.request_context import get_request_id
from .models import Note, Edit, Draft, Kind, Invalid
from .search import search, FieldName
from .drafts import markdown

router = APIRouter(prefix="/books/{book_id}", tags=["notes"])


async def access(
    book_id: str,
    request: Request,
    response: Response,
    user: Annotated[str, Depends(get_current_user_id)],
):
    if not user or any(c.isspace() or c == "\0" for c in user):
        raise Unauthorized()
    runtime = getattr(request.app.state, "task_runtime", None)
    if not runtime or not runtime.notebook:
        raise DependencyUnavailable()
    response.headers["Cache-Control"] = "no-store"
    return runtime.notebook, user, book_id, get_request_id(request)


Access = Annotated[tuple, Depends(access)]
Revision = Annotated[int, Query(ge=1)]


def reply(ctx, data):
    return ApiResponse(request_id=ctx[-1], data=data)


@router.post("/notes")
async def create(body: Note, ctx: Access):
    service, u, b, _ = ctx
    return reply(ctx, await service.create(u, b, body))


@router.get("/notes")
async def browse(
    ctx: Access,
    q: str = Query("", max_length=1000),
    field: FieldName = "all",
    kind: Kind | None = None,
    tag: str | None = None,
    after: AwareDatetime | None = None,
    before: AwareDatetime | None = None,
    deleted: bool = False,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
):
    service, u, b, _ = ctx
    rows = await service.store.list(u, b, "note", deleted, after, before)
    hits = await asyncio.to_thread(search, rows, q, field, kind, tag)
    return reply(ctx, dict(total=len(hits), items=hits[offset : offset + limit]))


@router.get("/notes/{key}")
async def get_note(key: str, ctx: Access):
    service, u, b, _ = ctx
    return reply(ctx, await service.store.get(u, b, "note", key))


@router.patch("/notes/{key}")
async def edit_note(key: str, body: Edit, ctx: Access):
    service, u, b, _ = ctx
    return reply(ctx, await service.edit(u, b, key, body))


@router.post("/drafts")
async def create_draft(body: Draft, ctx: Access):
    service, u, b, _ = ctx
    return reply(ctx, await service.draft(u, b, body))


@router.get("/drafts")
async def drafts(ctx: Access, deleted: bool = False):
    service, u, b, _ = ctx
    rows = await service.store.list(u, b, "draft", deleted)
    return reply(
        ctx,
        [
            dict(
                id=r["id"],
                revision=r["revision"],
                title=r["content"]["title"],
                updated_at=r["updated_at"],
            )
            for r in rows
        ],
    )


@router.get("/drafts/{key}")
async def detail(key: str, ctx: Access):
    service, u, b, _ = ctx
    return reply(ctx, await service.detail(u, b, key))


@router.put("/drafts/{key}")
async def update(key: str, body: Draft, revision: Revision, ctx: Access):
    service, u, b, _ = ctx
    return reply(ctx, await service.draft(u, b, body, key, revision))


@router.get("/drafts/{key}/markdown")
async def export(key: str, ctx: Access):
    service, u, b, _ = ctx
    row = await service.store.get(u, b, "draft", key)
    return Response(
        markdown(row["content"]),
        media_type="text/markdown",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": 'attachment; filename="reading.md"',
        },
    )


async def toggle(collection, key, ctx, revision, deleted):
    service, u, b, _ = ctx
    kind = {"notes": "note", "drafts": "draft"}.get(collection)
    if not kind:
        raise Invalid()
    return reply(ctx, await service.store.toggle(u, b, kind, key, revision, deleted))


@router.delete("/{collection}/{key}")
async def remove(
    collection: Literal["notes", "drafts"], key: str, ctx: Access, revision: Revision
):
    return await toggle(collection, key, ctx, revision, True)


@router.post("/{collection}/{key}/restore")
async def restore(
    collection: Literal["notes", "drafts"], key: str, ctx: Access, revision: Revision
):
    return await toggle(collection, key, ctx, revision, False)
