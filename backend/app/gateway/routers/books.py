"""books 模块的 HTTP 路由层。

===========================================================================
一、router 只做四件事
===========================================================================

    1. 声明 URL、HTTP 方法、请求体 / 响应体长什么样；
    2. 通过 Depends 拿到 BookService（数据库 session、对象存储、队列都在依赖里装配好）；
    3. 调 service 的公开方法，把返回的 CommandResult.data 塞进统一包络；
    4. 把 service 给的 status_code 写回响应（201 / 200 / 202）。

**不**在这里做的事：

    - 不写业务判断（书名长度、文件大小、状态机……全部在 service）；
    - 不写 try/except 把异常翻译成 HTTP（统一由 app.gateway.http 的异常处理器做）；
    - 不 commit / rollback（service 自己负责事务边界）；
    - 不直接碰 repository / 对象存储 / 队列。

一句话：router 是“翻译官”，把 HTTP 请求翻译成 service 调用，再把结果翻译回 HTTP。
业务规则全在 service 里，所以同一个 service 可以被 HTTP、worker、CLI 同时复用。

===========================================================================
二、service 方法 → 接口 对照表（接口文档 §9.2）
===========================================================================

    service 方法                                   HTTP
    ----------------------------------------------------------------------
    create_book(user_id, payload)                  POST   /api/v1/books               201/200
    create_book_from_upload(user_id, *, ...)       POST   /api/v1/books (multipart)   201/200
    refresh_upload_url(user_id, book_id)           POST   /api/v1/books/{id}/upload-url      200
    complete_upload(user_id, book_id, payload)     POST   /api/v1/books/{id}/upload/complete 202
    start_ingest(user_id, book_id, payload)        POST   /api/v1/books/{id}/ingest          202
    get_book(user_id, book_id)                     GET    /api/v1/books/{id}                 200
    get_latest_job(user_id, book_id)               GET    /api/v1/books/{id}/jobs/latest     200
    get_job(user_id, job_id)                       GET    /api/v1/jobs/{job_id}              200

service 里还有几个方法**故意不暴露成 HTTP**：

    require_ready(...)        给 workspace 模块“创建会话前”当门卫用的，不是接口；
    begin_job / update_job_progress / finish_job / fail_job
                              worker 处理任务时调用的回调，不经过 HTTP。

接口文档 §9.3 / §9.4 的列表、PATCH、DELETE、restore、purge、file-url，
service 目前还没有对应方法，所以这里也不“凭空”写接口——路由必须服务于
真实存在的业务能力，否则只是给客户端一个会 500 的空壳。

===========================================================================
三、为什么 POST /books 要按 Content-Type 分流
===========================================================================

接口文档 §9.2 要求同一个路径同时支持：

    application/json        → 只声明文件元信息，拿预签名 URL 自己上传（推荐）
    multipart/form-data     → 小文件（≤10MB）直接塞进表单，服务端代传（兜底）

FastAPI 的路由匹配只看“方法 + 路径”，同一个路径注册两个 POST 时只有第一个生效，
所以由 `_read_create_book` 依赖按 Content-Type 选择请求模型并执行 Pydantic 校验，
路由函数直接接收校验后的模型。两个媒体类型的请求结构由 OpenAPI 显式声明。

===========================================================================
四、响应长什么样
===========================================================================

统一包络（§2.2），由 `ApiResponse` 负责：

    {"code": "OK", "message": "success", "data": {...}, "request_id": "req_xxx"}

失败时由 `app.gateway.http.install_api` 的异常处理器统一生成：

    404 {"code": "BOOK_NOT_FOUND", "message": "...", "data": null, "request_id": "..."}

===========================================================================
五、调试提示
===========================================================================

对象存储 / 队列由 app.main 的 lifespan 从配置构建后挂到 app.state
（见 app/infra/storage、app/infra/queue）。默认 `.env` 用 memory 后端，
本地无需 MinIO / Redis 即可跑通；如果启动时没装配，`get_book_service`
会抛 503 DEPENDENCY_UNAVAILABLE，属于部署配置问题而不是用户输入问题。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import PlainTextResponse
from pydantic import ValidationError
from starlette.datastructures import UploadFile

from app.gateway.http import ApiResponse, get_request_id
from app.gateway.auth import get_current_user_id
from app.gateway.dependencies import get_book_service
from app.modules.books.exceptions import InvalidArgument
from app.gateway.schemas.books import DirectUploadRequest
from app.modules.books.schemas import (
    Book,
    BookDocumentPage,
    BookPage,
    CreateBookBody,
    CreateBookData,
    DirectUploadData,
    IngestData,
    IngestRequest,
    JobData,
    RefreshUploadData,
    UploadCompleteData,
    UploadCompleteRequest,
)
from app.modules.books.service import BookService

# /api/v1 下有两个资源：books 和 jobs。分开是为了让 OpenAPI 文档分组更清楚。
router = APIRouter(prefix="/api/v1")
books_router = APIRouter(prefix="/books", tags=["books"])
jobs_router = APIRouter(prefix="/jobs", tags=["jobs"])


# --------------------------------------------------------------------------- #
# 请求体解析：POST /books 的两种 Content-Type
# --------------------------------------------------------------------------- #


async def _read_json(request: Request) -> CreateBookBody:
    """解析并校验 application/json 请求体。"""
    try:
        raw = await request.json()
    except json.JSONDecodeError as exc:
        raise InvalidArgument("请求体不是合法的 JSON") from exc

    if not isinstance(raw, dict):
        raise InvalidArgument("请求体必须是 JSON 对象")

    try:
        return CreateBookBody.model_validate(raw)
    except ValidationError as exc:
        # 转成 FastAPI 自己的校验异常，交给统一处理器 → 422 包络。
        raise RequestValidationError(exc.errors()) from exc


def _optional_text(value: object) -> str | None:
    """表单字段 → 可选字符串：空字符串当作“没传”。"""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


async def _read_create_book(
    request: Request,
) -> AsyncIterator[CreateBookBody | DirectUploadRequest]:
    content_type = request.headers.get("content-type", "").lower()
    if not content_type.startswith("multipart/form-data"):
        yield await _read_json(request)
        return

    async with request.form() as form:
        upload = form.get("file")
        if not isinstance(upload, UploadFile):
            raise InvalidArgument("multipart 请求必须包含 file 字段")

        fields = {name: _optional_text(form.get(name)) for name in ("title", "author")}
        for name in ("skill_config", "metadata"):
            value = form.get(name)
            if value is not None and not isinstance(value, str):
                raise InvalidArgument(f"{name} 必须是 JSON 对象")
            fields[name] = _optional_text(value)

        try:
            payload = DirectUploadRequest.model_validate({"file": upload, **fields})
        except ValidationError as exc:
            error = exc.errors()[0]
            field = error["loc"][0]
            expected = (
                "合法的 JSON 对象" if error["type"] == "json_invalid" else "JSON 对象"
            )
            raise InvalidArgument(f"{field} 必须是{expected}") from exc

        yield payload


# --------------------------------------------------------------------------- #
# 创建书目 / 上传
# --------------------------------------------------------------------------- #

# 内联文件声明，使请求体 schema 不依赖路由挂载路径。
_create_book_json_schema = CreateBookBody.model_json_schema()
_create_book_json_schema["properties"]["file"] = _create_book_json_schema.pop("$defs")[
    "FileDecl"
]


@books_router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="创建书目（JSON：申请预签名直传；multipart：≤10MB 小文件兜底）",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": _create_book_json_schema},
                "multipart/form-data": {
                    "schema": DirectUploadRequest.model_json_schema()
                },
            },
        },
    },
    responses={
        # 这个路由有两个分支：JSON 返回 CreateBookData（带 upload 链接），
        # multipart 返回 DirectUploadData（没有 upload 字段），所以 data 用联合类型。
        200: {
            "model": ApiResponse[CreateBookData | DirectUploadData],
            "description": "秒传命中（reused=true）",
        },
        201: {"description": "新建书目（JSON 分支带 upload 链接）"},
    },
)
async def create_book(
    response: Response,
    user_id: Annotated[str, Depends(get_current_user_id)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[BookService, Depends(get_book_service)],
    payload: Annotated[
        CreateBookBody | DirectUploadRequest,
        Depends(_read_create_book, scope="function"),
    ],
) -> ApiResponse[CreateBookData | DirectUploadData]:
    """§9.2.1 创建书目 + §9.2.4 小文件直接上传。

    - JSON 分支：只登记“文件声明”（name / size / sha256 / mime），返回预签名
      URL，客户端自己 PUT 到对象存储；文件内容不经过我们的服务器。
    - multipart 分支：文件随表单一起上传，服务端代存，状态直接是 `uploaded`；
      之后还要再调 `POST /books/{id}/ingest` 才会开始解析。
    """
    if isinstance(payload, DirectUploadRequest):
        upload = payload.file
        result = await service.create_book_from_upload(
            user_id,
            filename=upload.filename or "upload",
            content=await upload.read(),
            content_type=upload.content_type,
            title=payload.title,
            author=payload.author,
            skill_config=payload.skill_config,
            metadata=payload.metadata,
        )
    else:
        result = await service.create_book(user_id, payload)

    # service 用 201 表示“新建”，200 表示“秒传 / 幂等复用”，
    # 状态码是业务判断的结果，路由层照抄即可，不要自己猜。
    response.status_code = result.status_code
    return ApiResponse[CreateBookData | DirectUploadData](
        data=result.data, request_id=request_id
    )


@books_router.post(
    "/{book_id}/upload-url",
    response_model=ApiResponse[RefreshUploadData],
    summary="重新申请上传链接（链接过期时用）",
)
async def refresh_upload_url(
    book_id: str,
    response: Response,
    user_id: Annotated[str, Depends(get_current_user_id)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[BookService, Depends(get_book_service)],
) -> ApiResponse[RefreshUploadData]:
    """§9.2.1 的补充：预签名 URL 默认 15 分钟过期，过期后换一张新链接。

    注意：换链接不改变文件声明（大小 / sha256 / 类型），只是重新签名同一个 key。
    """
    result = await service.refresh_upload_url(user_id, book_id)
    response.status_code = result.status_code
    return ApiResponse[RefreshUploadData](
        data=result.data,
        request_id=request_id,
    )


@books_router.post(
    "/{book_id}/upload/complete",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=ApiResponse[UploadCompleteData],
    summary="上传完成回执（服务端重算 sha256 / size）",
)
async def complete_upload(
    book_id: str,
    payload: UploadCompleteRequest,
    response: Response,
    user_id: Annotated[str, Depends(get_current_user_id)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[BookService, Depends(get_book_service)],
) -> ApiResponse[UploadCompleteData]:
    """§9.2.2：客户端直传成功后回调。

    服务端会去对象存储把文件重新读一遍、重算 size 和 sha256，与创建书目时的
    声明比对；一致才创建 ingest job 并投递队列，返回 202（任务已收下，解析未完成）。
    """
    result = await service.complete_upload(user_id, book_id, payload)
    response.status_code = result.status_code
    return ApiResponse[UploadCompleteData](
        data=result.data,
        request_id=request_id,
    )


@books_router.post(
    "/{book_id}/ingest",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=ApiResponse[IngestData],
    summary="开始解析 / 失败重试 / ready 后重新解析",
)
async def start_ingest(
    book_id: str,
    response: Response,
    user_id: Annotated[str, Depends(get_current_user_id)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[BookService, Depends(get_book_service)],
    payload: IngestRequest | None = None,
) -> ApiResponse[IngestData]:
    """§9.2.5：`mode=resume` 续跑，`mode=full` 清空旧切片后重建。

    请求体可以省略（默认 resume）。状态不对时 service 会抛：
    409 BOOK_INGEST_IN_PROGRESS / 409 BOOK_UPLOAD_REQUIRED 等，统一由异常处理器转响应。
    """
    result = await service.start_ingest(user_id, book_id, payload)
    response.status_code = result.status_code
    return ApiResponse[IngestData](
        data=result.data,
        request_id=request_id,
    )


# --------------------------------------------------------------------------- #
# 查询
# --------------------------------------------------------------------------- #


@books_router.get("", summary="查询当前用户的书架")
async def list_books(
    request: Request,
    user_id: Annotated[str, Depends(get_current_user_id)],
    service: Annotated[BookService, Depends(get_book_service)],
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 24,
) -> ApiResponse[BookPage]:
    return ApiResponse(
        request_id=get_request_id(request),
        data=await service.list_books(user_id, offset=offset, limit=limit),
    )


@books_router.get("/{book_id}/document", summary="读取当前索引版本的原文片段")
async def read_document(
    request: Request, response: Response, book_id: str,
    user_id: Annotated[str, Depends(get_current_user_id)],
    service: Annotated[BookService, Depends(get_book_service)],
    start: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 40,
) -> ApiResponse[BookDocumentPage]:
    page = await service.read_document(user_id, book_id, start=start, limit=limit)
    response.headers["Cache-Control"] = "private, no-store"
    return ApiResponse(request_id=get_request_id(request), data=page)


@books_router.get(
    "/{book_id}",
    response_model=ApiResponse[Book],
    summary="获取书本详情",
)
async def get_book(
    book_id: str,
    user_id: Annotated[str, Depends(get_current_user_id)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[BookService, Depends(get_book_service)],
) -> ApiResponse[Book]:
    """§9.3.2：只返回属于当前用户的书；别人的书统一 404，不泄露存在性。"""
    book = await service.get_book(user_id, book_id)
    return ApiResponse[Book](data=book, request_id=request_id)


@books_router.get(
    "/{book_id}/parsed-text",
    response_class=PlainTextResponse,
    summary="查看 PDF 解析文本",
)
async def get_parsed_text(
    book_id: str,
    user_id: Annotated[str, Depends(get_current_user_id)],
    service: Annotated[BookService, Depends(get_book_service)],
) -> PlainTextResponse:
    text = await service.get_parsed_text(user_id, book_id)
    return PlainTextResponse(
        text,
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@books_router.get(
    "/{book_id}/jobs/latest",
    response_model=ApiResponse[JobData],
    summary="查询最近一次解析任务",
)
async def get_latest_job(
    book_id: str,
    user_id: Annotated[str, Depends(get_current_user_id)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[BookService, Depends(get_book_service)],
) -> ApiResponse[JobData]:
    """§9.2.3：前端轮询进度用。

    返回 job（stage / progress / error）+ book_status，一次请求就能刷新两个状态。
    注意：目前的实现是普通查询，还不支持文档里提到的 `?wait=20s` 长轮询。
    """
    data = await service.get_latest_job(user_id, book_id)
    return ApiResponse[JobData](data=data, request_id=request_id)


@jobs_router.get(
    "/{job_id}",
    response_model=ApiResponse[JobData],
    summary="按 job_id 查询解析任务",
)
async def get_job(
    job_id: str,
    user_id: Annotated[str, Depends(get_current_user_id)],
    request_id: Annotated[str, Depends(get_request_id)],
    service: Annotated[BookService, Depends(get_book_service)],
) -> ApiResponse[JobData]:
    """§9.2.3：job 表没有 user_id，service 会先通过 job.book_id 找回书本再校验归属。"""
    data = await service.get_job(user_id, job_id)
    return ApiResponse[JobData](data=data, request_id=request_id)


# 把两个分组挂到同一个 router 上，app.main 只需要 include 一次。
router.include_router(books_router)
router.include_router(jobs_router)
