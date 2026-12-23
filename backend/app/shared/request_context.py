import asyncio
import re
from time import perf_counter
from uuid import uuid4

import structlog
from fastapi import Request
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.shared.ids import new_prefixed_id

logger = structlog.get_logger(__name__)
_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")


def get_request_id(request: Request) -> str:
    """取当前请求的 request_id。

    正常情况下由 `install_api()` 里的中间件生成；这里做兜底，
    保证单独挂载 router（例如单元测试）时也不会 500。
    """
    request_id = getattr(request.state, "request_id", None)
    if not request_id:
        request_id = new_prefixed_id("req")
        request.state.request_id = request_id
    return request_id


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        supplied_id = Headers(scope=scope).get("x-request-id", "")
        request_id = (
            supplied_id
            if _REQUEST_ID.fullmatch(supplied_id)
            else new_prefixed_id("req")
        )
        scope.setdefault("state", {})["request_id"] = request_id
        started = perf_counter()
        status_code = None
        outcome = "completed"

        async def send_response(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                MutableHeaders(scope=message)["X-Request-Id"] = request_id
            await send(message)

        with structlog.contextvars.bound_contextvars(
            request_id=request_id, trace_id=uuid4().hex
        ):
            try:
                await self.app(scope, receive, send_response)
            except asyncio.CancelledError:
                outcome = "cancelled"
                raise
            except Exception:
                outcome = "failed" if status_code is None else "stream_failed"
                logger.exception(
                    "http_request_failed", error_code="INTERNAL_ERROR", outcome=outcome
                )
                if status_code is not None:
                    raise
                response = JSONResponse(
                    {
                        "code": "INTERNAL_ERROR",
                        "message": "服务器内部错误",
                        "data": None,
                        "request_id": request_id,
                    },
                    status_code=500,
                )
                await response(scope, receive, send_response)
            finally:
                if (
                    outcome == "completed"
                    and status_code is not None
                    and status_code >= 400
                ):
                    outcome = "error"
                logger.info(
                    "http_request_completed",
                    method=scope["method"],
                    route=getattr(scope.get("route"), "path_format", "<unmatched>"),
                    status_code=status_code,
                    outcome=outcome,
                    elapsed_ms=round((perf_counter() - started) * 1000, 1),
                )
