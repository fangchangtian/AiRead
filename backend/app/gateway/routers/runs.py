import asyncio
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.types import Receive, Scope, Send

from ai_read_harness.contracts import JSONObject
from ai_read_harness.run.models import RunStatus
from ai_read_harness.threads import thread_key
from app.core.settings import settings
from app.core.exceptions import ApplicationError, DependencyUnavailable
from app.gateway.http import ApiResponse, IdempotencyKey, get_request_id
from app.gateway.routers.reading import Service, UserId, get_reading_chat
from app.gateway.schemas.reading import TurnRequest
from app.modules.runs.repository import RunRepository

router = APIRouter(prefix="/api/v1/runs", tags=["runs"])
_MAX_EVENT_SEQUENCE = 2**63 - 1
_STREAM_BATCH_SIZE = 100
_STREAM_POLL_SECONDS = 0.5
_STREAM_KEEPALIVE_SECONDS = 15
_STREAM_MAX_AGE_SECONDS = 300
_stream_slots = asyncio.BoundedSemaphore(settings.app.run_sse_max_connections)


class RunEventCursorInvalid(ApplicationError):
    status_code = 422
    code = "RUN_EVENT_CURSOR_INVALID"
    message = "事件游标超过该运行的最新事件序号"


class RunEventStreamBusy(ApplicationError):
    status_code = 503
    code = "RUN_EVENT_STREAM_BUSY"
    message = "运行事件订阅已达连接上限，请稍后重试"


class RunEventStream(StreamingResponse):
    media_type = "text/event-stream"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if _stream_slots.locked():
            raise RunEventStreamBusy()
        async with _stream_slots:
            await super().__call__(scope, receive, send)


class CreateRun(TurnRequest):
    session_id: UUID


class RunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    run_id: UUID = Field(validation_alias="id")
    thread_id: str
    workflow: str
    status: RunStatus
    attempt: int
    config_version: str
    cancel_requested_at: datetime | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    result: JSONObject | None
    error_code: str | None


class EventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    run_id: UUID
    sequence: int
    type: str
    data: JSONObject
    created_at: datetime


class EventPage(BaseModel):
    events: list[EventResponse]
    next_after: int


def get_runs(request: Request) -> RunRepository:
    repository = getattr(request.app.state, "run_repository", None)
    if repository is None:
        raise DependencyUnavailable("Run 存储尚未装配")
    return repository


Runs = Annotated[RunRepository, Depends(get_runs)]


@router.post(
    "", status_code=202, dependencies=[Depends(get_reading_chat)],
    responses={200: {"model": ApiResponse[RunResponse], "description": "Existing run"}},
)
async def create_run(
    request: Request, response: Response, body: CreateRun, key: IdempotencyKey,
    user_id: UserId, reading: Service, runs: Runs,
) -> ApiResponse[RunResponse]:
    await reading.authorize_session(user_id, body.session_id)
    run, created = await runs.create(
        user_id, key, thread_key("reading", body.session_id), "reading",
        body.model_dump(mode="json", exclude_none=True), request.app.state.run_config_version,
    )
    if not created:
        response.status_code = 200
    return ApiResponse(request_id=get_request_id(request), data=RunResponse.model_validate(run))


@router.get("/{run_id}")
async def get_run(
    request: Request, run_id: UUID, user_id: UserId, runs: Runs,
) -> ApiResponse[RunResponse]:
    run = await runs.get(user_id, run_id)
    return ApiResponse(request_id=get_request_id(request), data=RunResponse.model_validate(run))


@router.post("/{run_id}/cancel")
async def cancel_run(
    request: Request, run_id: UUID, user_id: UserId, runs: Runs,
) -> ApiResponse[RunResponse]:
    run = await runs.cancel(user_id, run_id)
    return ApiResponse(request_id=get_request_id(request), data=RunResponse.model_validate(run))


@router.get("/{run_id}/events")
async def read_events(
    request: Request, run_id: UUID, user_id: UserId, runs: Runs,
    after: Annotated[int, Query(ge=0, le=_MAX_EVENT_SEQUENCE)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> ApiResponse[EventPage]:
    events = await runs.events(user_id, run_id, after=after, limit=limit)
    return ApiResponse(
        request_id=get_request_id(request),
        data=EventPage(
            events=[EventResponse.model_validate(event) for event in events],
            next_after=events[-1].sequence if events else after,
        ),
    )


@router.get(
    "/{run_id}/events/stream", response_class=RunEventStream,
    responses={
        200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}},
        204: {"description": "Terminal Run with no unread events"},
        404: {"description": "Run not found"},
        503: {"description": "Event stream capacity reached"},
    },
)
async def stream_events(
    run_id: UUID, user_id: UserId, runs: Runs,
    after: Annotated[int, Query(ge=0, le=_MAX_EVENT_SEQUENCE)] = 0,
    last_event_id: Annotated[int | None, Header(alias="Last-Event-ID", ge=0, le=_MAX_EVENT_SEQUENCE)] = None,
) -> Response:
    start = after if last_event_id is None else last_event_id
    first_window = await runs.event_window(user_id, run_id, after=start, limit=_STREAM_BATCH_SIZE)
    if start > first_window[0].event_sequence:
        raise RunEventCursorInvalid()
    headers = {"Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no"}
    if RunStatus(first_window[0].status).terminal and not first_window[1]:
        return Response(status_code=204, headers=headers)

    async def generate() -> AsyncIterator[str]:
        run, events = first_window
        cursor = start
        loop = asyncio.get_running_loop()
        next_keepalive = loop.time()
        expires_at = next_keepalive + _STREAM_MAX_AGE_SECONDS
        while loop.time() < expires_at:
            for event in events:
                cursor = event.sequence
                yield f"id: {cursor}\ndata: {EventResponse.model_validate(event).model_dump_json()}\n\n"
                next_keepalive = loop.time() + _STREAM_KEEPALIVE_SECONDS
            if RunStatus(run.status).terminal and cursor >= run.event_sequence:
                return
            if not events or cursor >= run.event_sequence:
                if loop.time() >= next_keepalive:
                    yield ": keepalive\n\n"
                    next_keepalive = loop.time() + _STREAM_KEEPALIVE_SECONDS
                await asyncio.sleep(_STREAM_POLL_SECONDS)
            run, events = await runs.event_window(user_id, run_id, after=cursor, limit=_STREAM_BATCH_SIZE)

    return RunEventStream(generate(), headers=headers)
