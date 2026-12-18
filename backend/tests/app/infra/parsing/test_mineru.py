"""MinerU 客户端测试：用 httpx.MockTransport 模拟整条批次流程。

不访问真实 MinerU，但会走真实的请求构造、状态机、压缩包解析和错误映射，
所以接口路径、鉴权头、超时/失败分类都能在这里验证。
"""

from __future__ import annotations

import io
import zipfile

import httpx
import pytest

from app.infra.parsing.mineru import MinerUClient
from ai_read_harness.rag.parsing.errors import (
    PermanentParseError,
    RetryableParseError,
)


def _zip_with_markdown(markdown: str, name: str = "full.md") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(name, markdown)
    return buffer.getvalue()


def _client(handler, **kwargs) -> MinerUClient:
    return MinerUClient(
        token="test-token",
        base_url="https://mineru.test",
        poll_interval=0,
        transport=httpx.MockTransport(handler),
        **kwargs,
    )


async def test_mineru_parses_full_batch_flow():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)

        if request.url.path == "/api/v4/file-urls/batch":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "batch_id": "batch-1",
                        "file_urls": ["https://upload.test/book.pdf"],
                    },
                },
            )
        if request.url.host == "upload.test":
            return httpx.Response(200)
        if request.url.path == "/api/v4/extract-results/batch/batch-1":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "extract_result": [
                            {
                                "file_name": "book.pdf",
                                "state": "done",
                                "full_zip_url": "https://cdn.test/result.zip",
                            }
                        ]
                    },
                },
            )
        if request.url.host == "cdn.test":
            return httpx.Response(
                200,
                content=_zip_with_markdown("# 第一章\n\n正文"),
            )
        raise AssertionError(f"未预期的请求：{request.url}")

    markdown = await _client(handler).parse_pdf(
        data=b"%PDF-1.7",
        file_name="book.pdf",
    )

    assert "# 第一章" in markdown
    assert requests[0].headers["Authorization"] == "Bearer test-token"
    # 上传链接是签名地址，不能带 Authorization。
    upload = next(r for r in requests if r.url.host == "upload.test")
    assert "Authorization" not in upload.headers


async def test_mineru_auth_failure_is_permanent():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"code": -1, "msg": "unauthorized"})

    with pytest.raises(PermanentParseError) as exc_info:
        await _client(handler).parse_pdf(data=b"x", file_name="a.pdf")

    assert exc_info.value.code == "MINERU_AUTH_FAILED"
    assert exc_info.value.retryable is False


async def test_mineru_server_error_is_retryable():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="unavailable")

    with pytest.raises(RetryableParseError) as exc_info:
        await _client(handler).parse_pdf(data=b"x", file_name="a.pdf")

    assert exc_info.value.code == "MINERU_UNAVAILABLE"
    assert exc_info.value.retryable is True


async def test_mineru_failed_state_is_permanent():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v4/file-urls/batch":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "batch_id": "batch-1",
                        "file_urls": ["https://upload.test/a.pdf"],
                    },
                },
            )
        if request.url.host == "upload.test":
            return httpx.Response(200)
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "extract_result": [
                        {"state": "failed", "err_msg": "encrypted pdf"}
                    ]
                },
            },
        )

    with pytest.raises(PermanentParseError) as exc_info:
        await _client(handler).parse_pdf(data=b"x", file_name="a.pdf")

    assert exc_info.value.code == "MINERU_FAILED"


async def test_mineru_poll_timeout_is_retryable():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v4/file-urls/batch":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "batch_id": "batch-1",
                        "file_urls": ["https://upload.test/a.pdf"],
                    },
                },
            )
        if request.url.host == "upload.test":
            return httpx.Response(200)
        return httpx.Response(
            200,
            json={"code": 0, "data": {"extract_result": [{"state": "running"}]}},
        )

    with pytest.raises(RetryableParseError) as exc_info:
        await _client(handler, poll_timeout=0).parse_pdf(
            data=b"x",
            file_name="a.pdf",
        )

    assert exc_info.value.code == "MINERU_TIMEOUT"


async def test_mineru_result_without_markdown_is_permanent():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v4/file-urls/batch":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "batch_id": "batch-1",
                        "file_urls": ["https://upload.test/a.pdf"],
                    },
                },
            )
        if request.url.host == "upload.test":
            return httpx.Response(200)
        if request.url.path == "/api/v4/extract-results/batch/batch-1":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "extract_result": [
                            {
                                "state": "done",
                                "full_zip_url": "https://cdn.test/result.zip",
                            }
                        ]
                    },
                },
            )
        return httpx.Response(
            200,
            content=_zip_with_markdown("{}", name="full.json"),
        )

    with pytest.raises(PermanentParseError) as exc_info:
        await _client(handler).parse_pdf(data=b"x", file_name="a.pdf")

    assert exc_info.value.code == "MINERU_NO_MARKDOWN"
