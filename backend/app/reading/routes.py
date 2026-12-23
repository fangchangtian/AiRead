from typing import Annotated
from fastapi import APIRouter, Depends, Request, Response, HTTPException
from app.shared.auth import get_current_user_id
from app.shared.exceptions import DependencyUnavailable, Unauthorized
from app.shared.http import ApiResponse, IdempotencyKey
from app.shared.request_context import get_request_id
from app.books.models import ReadingAnchor
from .models import (
    NewSession,
    Highlight,
    SessionEdit,
    InvalidReading,
    Branch,
    BranchResult,
    ReadingSession,
    ReadingTurn,
    ReadingProgress,
)

router = APIRouter(prefix="/reading", tags=["reading"])


async def access(
    request: Request,
    response: Response,
    user: Annotated[str, Depends(get_current_user_id)],
):
    if not user or any(c.isspace() or c == "\0" for c in user):
        raise Unauthorized()
    response.headers["Cache-Control"] = "no-store"
    runtime = getattr(request.app.state, "task_runtime", None)
    if not runtime or not runtime.reading:
        raise DependencyUnavailable()
    return runtime.reading, user, get_request_id(request)


def single_key(request: Request, key: IdempotencyKey):
    if len(request.headers.getlist("idempotency-key")) != 1:
        raise HTTPException(422)
    return key


Access = Annotated[tuple, Depends(access)]
Key = Annotated[str, Depends(single_key)]


@router.post("/sessions")
async def create_session(
    body: NewSession, ctx: Access, key: Key
) -> ApiResponse[ReadingSession]:
    service, user, rid = ctx
    return ApiResponse(
        data=await service.create(user, key, body.book_id), request_id=rid
    )


@router.get("/sessions")
async def list_sessions(book_id: str, ctx: Access) -> ApiResponse[list[ReadingSession]]:
    service, user, rid = ctx
    await service.books.store.get(user, book_id)
    return ApiResponse(
        data=await service.sessions.list_sessions(user, book_id), request_id=rid
    )


@router.get("/sessions/{session_id}")
async def get_session(session_id: str, ctx: Access) -> ApiResponse[ReadingSession]:
    service, user, rid = ctx
    return ApiResponse(
        data=await service.sessions.get(user, session_id), request_id=rid
    )


@router.get("/sessions/{session_id}/history")
async def history(session_id: str, ctx: Access) -> ApiResponse[list[ReadingTurn]]:
    service, user, rid = ctx
    return ApiResponse(
        data=await service.sessions.history(user, session_id), request_id=rid
    )


@router.post("/sessions/{session_id}/branches")
async def branch(
    session_id: str, body: Branch, ctx: Access, key: Key
) -> ApiResponse[BranchResult]:
    service, user, rid = ctx
    return ApiResponse(
        data=await service.branch(user, key, session_id, body), request_id=rid
    )


@router.get("/progress/{book_id}")
async def get_progress(
    book_id: str, ctx: Access
) -> ApiResponse[ReadingProgress | None]:
    service, user, rid = ctx
    await service.books.store.get(user, book_id)
    return ApiResponse(
        data=await service.sessions.progress(user, book_id), request_id=rid
    )


@router.put("/progress/{book_id}")
async def save_progress(
    book_id: str, body: ReadingAnchor, ctx: Access
) -> ApiResponse[ReadingProgress]:
    service, user, rid = ctx
    return ApiResponse(
        data=await service.save_progress(user, book_id, body), request_id=rid
    )


@router.patch("/sessions/{session_id}")
async def edit_session(session_id: str, body: SessionEdit, ctx: Access):
    service, user, rid = ctx
    return ApiResponse(
        data=await service.sessions.edit(user, session_id, body), request_id=rid
    )


@router.get("/highlights")
async def marks(book_id: str, version_id: str, ctx: Access):
    service, user, rid = ctx
    await service.books.store.published_length(user, book_id, version_id)
    return ApiResponse(
        data=await service.sessions.marks(user, book_id, version_id), request_id=rid
    )


@router.post("/highlights")
async def mark(body: Highlight, ctx: Access):
    service, user, rid = ctx
    a = body.anchor
    if a.start == a.end or a.end > await service.books.store.published_length(
        user, a.book_id, a.version_id
    ):
        raise InvalidReading()
    return ApiResponse(
        data=await service.sessions.highlight(user, body), request_id=rid
    )


@router.delete("/highlights/{key}")
async def remove_mark(key: str, ctx: Access):
    service, user, rid = ctx
    await service.sessions.remove_mark(user, key)
    return ApiResponse(data=True, request_id=rid)


@router.get("/sessions/{session_id}/queue")
async def queue(session_id: str, ctx: Access):
    service, user, rid = ctx
    return ApiResponse(
        data=await service.sessions.queue(user, session_id), request_id=rid
    )


@router.get("/tasks/{task_id}/events")
async def preview(task_id: str, request: Request, ctx: Access):
    from fastapi.responses import StreamingResponse
    from .preview import events

    _, user, _ = ctx
    runtime = request.app.state.task_runtime
    task = await runtime.tasks.get(user_id=user, task_id=task_id)
    if task.task_type != "reading.ask":
        raise InvalidReading()
    return StreamingResponse(
        events(runtime, user, task_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
