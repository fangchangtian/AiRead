from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response

from app.bootstrap.reading import bind_reading_callbacks
from app.gateway.http import ApiResponse, IdempotencyKey, get_request_id
from app.gateway.auth import get_current_user_id
from app.core.settings import settings
from app.core.exceptions import DependencyUnavailable
from app.modules.reading.contracts import ReadingChat, ReadingModelUnavailable
from app.modules.reading.service import ReadingService
from app.gateway.schemas.reading import (
    BranchRequest, SessionPage, SessionResponse, SessionUpdateRequest, TurnRequest, TurnResponse,
)

router = APIRouter(prefix="/api/v1", tags=["reading"])


class ReadingQADisabled(DependencyUnavailable):
    code = "READING_QA_DISABLED"
    message = "阅读问答暂未启用"


def get_reading_service(request: Request) -> ReadingService:
    service = getattr(request.app.state, "reading_service", None)
    if service is None:
        raise DependencyUnavailable("阅读会话服务尚未装配")
    return service


def get_reading_chat(request: Request) -> ReadingChat:
    if not settings.retrieval.qa_enabled:
        raise ReadingQADisabled()
    model = getattr(request.app.state, "reading_chat", None)
    if model is None:
        raise ReadingModelUnavailable()
    return model


UserId = Annotated[str, Depends(get_current_user_id)]
Service = Annotated[ReadingService, Depends(get_reading_service)]
Chat = Annotated[ReadingChat, Depends(get_reading_chat)]


@router.post("/books/{book_id}/reading-sessions", status_code=201)
async def create_session(
    request: Request, book_id: str, user_id: UserId, service: Service,
) -> ApiResponse[SessionResponse]:
    session = await service.create_session(user_id, book_id)
    return ApiResponse(
        request_id=get_request_id(request),
        data=SessionResponse.from_session(session),
    )


@router.get("/books/{book_id}/reading-sessions")
async def list_sessions(
    request: Request, book_id: str, user_id: UserId, service: Service,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    archived: bool = False,
) -> ApiResponse[SessionPage]:
    sessions = await service.list_sessions(user_id, book_id, offset=offset, limit=limit + 1, archived=archived)
    return ApiResponse(
        request_id=get_request_id(request),
        data=SessionPage(
            items=[SessionResponse.from_session(session) for session in sessions[:limit]],
            next_offset=offset + limit if len(sessions) > limit else None,
        ),
    )


@router.get("/reading-sessions/{session_id}")
async def get_session(
    request: Request, session_id: UUID, user_id: UserId, service: Service,
) -> ApiResponse[SessionResponse]:
    session = await service.get_session(user_id, session_id)
    return ApiResponse(request_id=get_request_id(request), data=SessionResponse.from_session(session))


@router.patch("/reading-sessions/{session_id}")
async def update_session(
    request: Request, session_id: UUID, body: SessionUpdateRequest, user_id: UserId, service: Service,
) -> ApiResponse[SessionResponse]:
    session = await service.update_session(user_id, session_id, title=body.title, archived=body.archived)
    return ApiResponse(request_id=get_request_id(request), data=SessionResponse.from_session(session))


@router.post("/reading-sessions/{session_id}/branches", status_code=201)
async def create_branch(
    request: Request, response: Response, session_id: UUID, body: BranchRequest,
    key: IdempotencyKey, user_id: UserId, service: Service,
) -> ApiResponse[SessionResponse]:
    session, created = await service.create_branch(user_id, session_id, body.fork_turn_id, key)
    if not created:
        response.status_code = 200
    return ApiResponse(request_id=get_request_id(request), data=SessionResponse.from_session(session))


@router.post("/reading-sessions/{session_id}/turns")
async def submit_turn(
    request: Request, session_id: UUID, body: TurnRequest, user_id: UserId,
    service: Service, model: Chat,
) -> ApiResponse[TurnResponse]:
    rewrite, generate = bind_reading_callbacks(model, service, user_id, session_id)
    turn = await service.run_turn(
        user_id, session_id, body.turn_id, body.question, rewrite=rewrite, generate=generate,
        reading_anchor=body.reading_anchor,
    )
    return ApiResponse(request_id=get_request_id(request), data=TurnResponse.from_turn(turn))


@router.get("/reading-sessions/{session_id}/turns")
async def read_history(
    request: Request, session_id: UUID, user_id: UserId, service: Service,
) -> ApiResponse[list[TurnResponse]]:
    turns = await service.read_history(user_id, session_id)
    return ApiResponse(request_id=get_request_id(request), data=[TurnResponse.from_turn(turn) for turn in turns])
