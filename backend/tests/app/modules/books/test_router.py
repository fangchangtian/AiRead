"""books 路由层测试。

不连数据库：用 `app.dependency_overrides[get_book_service]` 把整个 service
换成内存 fake。路由层本来就只做“HTTP ↔ service”的翻译，这样测最省事，
也正好验证依赖注入把边界切得够干净。

运行：pytest tests/modules/books/test_router.py -q
"""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI

from app.gateway.http import install_api
from app.gateway.dependencies import get_book_service
from app.modules.books.exceptions import BookNotFound
from app.gateway.routers.books import router
from app.modules.books.schemas import (
    Book as BookSchema,
    CreateBookData,
    DirectUploadData,
    FileSummary,
    Job,
    JobData,
)
from app.modules.books.service import CommandResult

pytestmark = pytest.mark.asyncio


def _book(status: str = "draft") -> BookSchema:
    return BookSchema(
        id="book_1",
        title="庄子",
        status=status,
        file=FileSummary(name="zhuangzi.pdf", size=1024, mime="application/pdf"),
    )


class FakeBookService:
    """记录调用参数，并按需返回 / 抛错。"""

    def __init__(self) -> None:
        self.created: tuple[str, object] | None = None
        self.uploaded: tuple[str, dict[str, object]] | None = None
        self.error: Exception | None = None
        self.status_code = 201

    async def create_book(self, user_id, payload):
        self.created = (user_id, payload)
        return CommandResult(
            data=CreateBookData(book=_book(), upload=None, reused=False),
            status_code=self.status_code,
        )

    async def create_book_from_upload(self, user_id, **kwargs):
        self.uploaded = (user_id, kwargs)
        return CommandResult(
            data=DirectUploadData(book=_book("uploaded"), reused=False),
            status_code=self.status_code,
        )

    async def get_book(self, user_id, book_id):
        if self.error is not None:
            raise self.error
        return _book("ready")

    async def get_job(self, user_id, job_id):
        return JobData(
            job=Job(id=job_id, type="ingest", stage="parse", progress=0),
            book_status="parsing",
        )


def _build_app(service: FakeBookService) -> FastAPI:
    app = FastAPI()
    install_api(app)
    app.include_router(router)
    app.dependency_overrides[get_book_service] = lambda: service
    return app


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    )


async def test_create_book_json_returns_201_envelope():
    service = FakeBookService()
    async with _client(_build_app(service)) as client:
        response = await client.post(
            "/api/v1/books",
            headers={"X-User-Id": "u_1"},
            json={
                "title": "庄子",
                "file": {
                    "name": "zhuangzi.pdf",
                    "size": 1024,
                    "sha256": "a" * 64,
                    "mime": "application/pdf",
                },
            },
        )

    assert response.status_code == 201
    body = response.json()
    assert body["code"] == "OK"
    assert body["message"] == "success"
    assert body["request_id"].startswith("req_")
    assert body["data"]["book"]["id"] == "book_1"

    # service 拿到的是“校验过的 DTO”，user_id 来自依赖。
    user_id, payload = service.created
    assert user_id == "u_1"
    assert payload.file.sha256 == "a" * 64


async def test_create_book_honours_service_status_code():
    """秒传时 service 返回 200，路由必须照抄，而不是固定写 201。"""
    service = FakeBookService()
    service.status_code = 200
    async with _client(_build_app(service)) as client:
        response = await client.post(
            "/api/v1/books",
            headers={"X-User-Id": "u_1"},
            json={
                "file": {
                    "name": "zhuangzi.pdf",
                    "size": 1024,
                    "sha256": "a" * 64,
                    "mime": "application/pdf",
                }
            },
        )
    assert response.status_code == 200


async def test_create_book_multipart_passes_file_to_service():
    service = FakeBookService()
    async with _client(_build_app(service)) as client:
        response = await client.post(
            "/api/v1/books",
            headers={"X-User-Id": "u_1"},
            data={
                "title": "庄子",
                "metadata": '{"source": "test"}',
                "skill_config": "  ",
            },
            files={"file": ("zhuangzi.txt", b"hello", "text/plain")},
        )

    assert response.status_code == 201
    user_id, kwargs = service.uploaded
    assert user_id == "u_1"
    assert kwargs["filename"] == "zhuangzi.txt"
    assert kwargs["content"] == b"hello"
    assert kwargs["content_type"] == "text/plain"
    assert kwargs["title"] == "庄子"
    assert kwargs["metadata"] == {"source": "test"}
    assert kwargs["skill_config"] is None


async def test_create_book_openapi_describes_both_request_models():
    operation = _build_app(FakeBookService()).openapi()["paths"]["/api/v1/books"][
        "post"
    ]
    request_body = operation["requestBody"]
    assert request_body["required"] is True

    json_schema = request_body["content"]["application/json"]["schema"]
    assert json_schema["required"] == ["file"]
    assert "book_id" not in json_schema["properties"]
    assert json_schema["properties"]["file"]["required"] == [
        "name",
        "size",
        "sha256",
        "mime",
    ]

    form_schema = request_body["content"]["multipart/form-data"]["schema"]
    assert form_schema["required"] == ["file"]
    assert "book_id" not in form_schema["properties"]
    assert form_schema["properties"]["file"]["format"] == "binary"


async def test_domain_error_is_mapped_to_404_envelope():
    service = FakeBookService()
    service.error = BookNotFound()
    async with _client(_build_app(service)) as client:
        response = await client.get(
            "/api/v1/books/book_1",
            headers={"X-User-Id": "u_1"},
        )

    assert response.status_code == 404
    body = response.json()
    assert body["code"] == "BOOK_NOT_FOUND"
    assert body["data"] is None
    assert body["request_id"].startswith("req_")


async def test_missing_user_header_returns_401():
    service = FakeBookService()
    async with _client(_build_app(service)) as client:
        response = await client.get("/api/v1/books/book_1")

    assert response.status_code == 401
    assert response.json()["code"] == "UNAUTHORIZED"


async def test_invalid_json_body_returns_422_envelope():
    service = FakeBookService()
    async with _client(_build_app(service)) as client:
        response = await client.post(
            "/api/v1/books",
            headers={"X-User-Id": "u_1"},
            json={"title": "缺了 file 字段"},
        )

    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "INVALID_ARGUMENT"
    assert "file" in body["message"]


async def test_get_job_route():
    service = FakeBookService()
    async with _client(_build_app(service)) as client:
        response = await client.get(
            "/api/v1/jobs/job_1",
            headers={"X-User-Id": "u_1"},
        )

    assert response.status_code == 200
    assert response.json()["data"]["job"]["id"] == "job_1"
