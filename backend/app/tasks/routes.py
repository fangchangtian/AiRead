"""Authenticated task endpoints. Only public projections leave the App."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response, HTTPException

from app.shared.auth import get_current_user_id
from app.shared.exceptions import DependencyUnavailable, Unauthorized
from app.shared.http import ApiResponse, IdempotencyKey
from app.shared.request_context import get_request_id
from .schemas import CreateTask, TaskReceipt, TaskSnapshot

router = APIRouter(prefix="/tasks", tags=["tasks"])
User = Annotated[str, Depends(get_current_user_id)]


def _runtime(request: Request, user: str):
    if not user or any(c.isspace() or c == "\0" for c in user):
        raise Unauthorized()
    runtime = getattr(request.app.state, "task_runtime", None)
    if runtime is None or runtime.poller.done():
        raise DependencyUnavailable()
    return runtime


def _receipt(
    request: Request, response: Response, task_id: str
) -> ApiResponse[TaskReceipt]:
    response.headers["Location"] = str(
        request.app.url_path_for("get_task", task_id=task_id)
    )
    response.headers["Cache-Control"] = "no-store"
    return ApiResponse(
        data=TaskReceipt(task_id=task_id), request_id=get_request_id(request)
    )


@router.post("", status_code=202)
async def create_task(
    request: Request,
    response: Response,
    body: CreateTask,
    user: User,
    key: IdempotencyKey,
) -> ApiResponse[TaskReceipt]:
    if len(request.headers.getlist("idempotency-key")) != 1:
        raise HTTPException(422)
    runtime = _runtime(request, user)
    task = await runtime.tasks.accept(
        user_id=user, task_type=body.task_type, idempotency_key=key, input=body.input
    )
    runtime.wake.set()
    return _receipt(request, response, task.task_id)


@router.get("/{task_id}")
async def get_task(
    request: Request, response: Response, task_id: str, user: User
) -> ApiResponse[TaskSnapshot]:
    runtime = _runtime(request, user)
    from .status import public_snapshot

    task = await runtime.tasks.get(user_id=user, task_id=task_id)
    snapshot = await public_snapshot(task, runtime.runs)
    if (
        snapshot.status == "queued"
        and task.ordering_key
        and task.task_type == "reading.ask"
    ):
        snapshot = snapshot.model_copy(
            update={"queue_blocked": await runtime.tasks.repository.has_blocker(task)}
        )
    response.headers["Cache-Control"] = "no-store"
    return ApiResponse(data=snapshot, request_id=get_request_id(request))


@router.post("/{task_id}/recheck", status_code=202)
async def recheck_task(
    request: Request, response: Response, task_id: str, user: User
) -> ApiResponse[TaskReceipt]:
    from ai_read_harness.exceptions import HarnessError
    from ai_read_harness.run.lifecycle import RunStatus

    runtime = _runtime(request, user)
    task = await runtime.tasks.get(user_id=user, task_id=task_id)
    if not task.can_recheck:
        raise HTTPException(409)
    try:
        intent = task.submission()
        if (
            intent is None
            or (await runtime.runs.verify_submission(intent)).status
            is not RunStatus.COMPLETED
        ):
            raise HTTPException(409)
    except (ValueError, HarnessError):
        raise HTTPException(409) from None
    if not await runtime.tasks.repository.recheck(task):
        raise HTTPException(409)
    runtime.wake.set()
    return _receipt(request, response, task.task_id)


@router.post("/{task_id}/cancel", status_code=202)
async def cancel_task(
    request: Request, response: Response, task_id: str, user: User
) -> ApiResponse[TaskReceipt]:
    runtime = _runtime(request, user)
    task = await runtime.tasks.cancel(user_id=user, task_id=task_id)
    runtime.wake.set()
    return _receipt(request, response, task.task_id)
