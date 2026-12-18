"""HTTP 层通用件：统一响应包络、request_id、异常 → 响应。

接口文档 §2.2 约定，所有 HTTP 响应都长这样：

    成功：{"code": "OK", "message": "success", "data": {...}, "request_id": "req_xxx"}
    失败：{"code": "BOOK_NOT_FOUND", "message": "...", "data": null, "request_id": "req_xxx"}

为什么要把这套东西单独放一层？
- 路由函数只关心“调哪个 service 方法、拿什么数据”；
- 包络、request_id、异常转 HTTP 这些“所有接口都一样”的事，统一在这里做；
- service 继续只抛领域异常，不需要知道 HTTP 的存在。

使用方式（见 app/main.py）：

    app = FastAPI(...)
    install_api(app)          # 装中间件 + 异常处理器
    app.include_router(books_router)
"""

from __future__ import annotations

from typing import Annotated, Generic, TypeVar

from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.utils import is_body_allowed_for_status_code
from pydantic import BaseModel
from starlette.exceptions import HTTPException

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", pattern=r"^[!-~]{1,128}$")]

from app.gateway.middleware.request_context import RequestContextMiddleware, get_request_id
from app.core.exceptions import ApplicationError

T = TypeVar("T")


class ApiResponse(BaseModel, Generic[T]):
    """统一响应包络。

    泛型 `T` 是 data 的类型：`ApiResponse[Book]`、`ApiResponse[JobData]` 等。
    用它当 response_model 的好处：
    - OpenAPI 文档里能看到 data 的完整结构；
    - 返回前会按模型校验，字段写错会立刻暴露，而不是把脏数据发给客户端。
    """

    code: str = "OK"
    message: str = "success"
    data: T | None = None
    request_id: str


def _error_payload(request: Request, code: str, message: str) -> dict[str, object]:
    """失败响应体：data 固定为 null（§2.2）。"""
    return {
        "code": code,
        "message": message,
        "data": None,
        "request_id": get_request_id(request),
    }


def install_api(app: FastAPI) -> None:
    """把 request_id 中间件和统一异常处理器装到 app 上。"""

    app.add_middleware(RequestContextMiddleware)

    @app.exception_handler(HTTPException)
    async def handle_http_error(request: Request, exc: HTTPException) -> Response:
        if not is_body_allowed_for_status_code(exc.status_code):
            return Response(status_code=exc.status_code, headers=exc.headers)
        code, message = {
            404: ("NOT_FOUND", "请求的资源不存在"),
            405: ("METHOD_NOT_ALLOWED", "请求方法不受支持"),
        }.get(exc.status_code, ("HTTP_ERROR", "请求处理失败"))
        return JSONResponse(
            status_code=exc.status_code,
            content=_error_payload(request, code, message),
            headers=exc.headers,
        )

    @app.exception_handler(ApplicationError)
    async def handle_application_error(
        request: Request,
        exc: ApplicationError,
    ) -> JSONResponse:
        """领域异常 → 对应的 HTTP 状态码 + 统一错误包络。

        例如 `BookNotFound`（status_code=404, code="BOOK_NOT_FOUND"）会变成：
        404 {"code": "BOOK_NOT_FOUND", "message": "...", "data": null, "request_id": "..."}
        """
        return JSONResponse(
            status_code=exc.status_code,
            content=_error_payload(request, exc.code, exc.message),
        )

    @app.exception_handler(RequestValidationError)
    async def handle_request_validation_error(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        """请求体 / 查询参数校验失败 → 422 INVALID_ARGUMENT。

        使用第一条错误的字段位置和固定文案，避免回显输入值。
        """
        errors = exc.errors()
        first = errors[0] if errors else {}
        location = ".".join(
            str(part) for part in first.get("loc", ()) if part != "body"
        )
        detail = "请求参数不合法"
        message = f"{location}：{detail}" if location else detail
        return JSONResponse(
            status_code=422,
            content=_error_payload(request, "INVALID_ARGUMENT", message),
        )
