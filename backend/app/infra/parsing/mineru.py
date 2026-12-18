"""MinerU 客户端：重量级兜底解析，把 PDF 交给 MinerU 换成 Markdown。

什么时候用它？
只有轻量抽取（PyMuPDF）通过质量门失败时——扫描件、双栏、表格公式多、
页眉页脚混进正文等。正常 PDF 不该走这里，因为要排队、要计费、还依赖外部服务。

接口按 MinerU 官方“批次上传”流程实现：
1. POST /api/v4/file-urls/batch 申请上传链接（同时创建解析批次）；
2. PUT 文件到返回的链接（该链接自带签名，不能再加 Authorization）；
3. GET /api/v4/extract-results/batch/{batch_id} 轮询状态；
4. state=done 后下载 full_zip_url 里的 full.md。

如果 MinerU 调整接口，只需要改这个文件，解析器的对外契约不变。
"""

from __future__ import annotations

import asyncio
import io
import time
import zipfile
from typing import Any

import httpx
from structlog import get_logger

from ai_read_harness.rag.parsing.errors import (
    PermanentParseError,
    RetryableParseError,
)

logger = get_logger(__name__)

_BATCH_PATH = "/api/v4/file-urls/batch"
_RESULT_PATH = "/api/v4/extract-results/batch/{batch_id}"

# 状态机里代表“还在跑”的值；其余未知状态也按“继续等”处理。
_RUNNING_STATES = frozenset({"pending", "running", "converting", "waiting"})


class MinerUClient:
    """MinerU 的异步客户端。"""

    def __init__(
        self,
        *,
        token: str,
        base_url: str = "https://mineru.net",
        timeout: float = 30.0,
        poll_interval: float = 3.0,
        poll_timeout: float = 900.0,
        language: str = "ch",
        enable_formula: bool = True,
        enable_table: bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        """参数：

        token：MINERU_TOKEN，必填；
        base_url：接口地址，本地代理或私有化部署时改它；
        timeout：单次 HTTP 请求超时（秒）；
        poll_interval：轮询间隔（秒）；
        poll_timeout：从提交到出结果的总超时（秒）；
        language：OCR 语言，中文书用 ch；
        transport / client：测试时注入，生产不传。
        """
        if not token:
            raise ValueError("MINERU_TOKEN 不能为空")

        self._token = token
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._poll_interval = poll_interval
        self._poll_timeout = poll_timeout
        self._language = language
        self._enable_formula = enable_formula
        self._enable_table = enable_table
        self._transport = transport
        self._client = client

    async def parse_pdf(self, *, data: bytes, file_name: str) -> str:
        """提交 PDF，轮询直到完成，返回 full.md 的内容。"""
        if self._client is not None:
            return await self._parse(self._client, data, file_name)

        async with httpx.AsyncClient(
            timeout=self._timeout,
            transport=self._transport,
        ) as client:
            return await self._parse(client, data, file_name)

    async def _parse(
        self,
        client: httpx.AsyncClient,
        data: bytes,
        file_name: str,
    ) -> str:
        batch_id, upload_url = await self._create_batch(client, file_name)
        await self._upload(client, upload_url, data)
        zip_url = await self._wait_for_zip(client, batch_id, file_name)
        zip_bytes = await self._download(client, zip_url)
        return _markdown_from_zip(zip_bytes)

    async def _create_batch(
        self,
        client: httpx.AsyncClient,
        file_name: str,
    ) -> tuple[str, str]:
        """申请上传链接并创建批次，返回 (batch_id, upload_url)。"""
        response = await self._request(
            client.post(
                f"{self._base_url}{_BATCH_PATH}",
                headers=self._auth_headers(),
                json={
                    "enable_formula": self._enable_formula,
                    "enable_table": self._enable_table,
                    "language": self._language,
                    "files": [{"name": file_name, "is_ocr": False}],
                },
            ),
            action="申请上传链接",
        )
        data = _payload_data(response, action="申请上传链接")

        batch_id = data.get("batch_id")
        urls = data.get("file_urls") or []
        if not isinstance(batch_id, str) or not batch_id or not urls:
            raise PermanentParseError(
                "MinerU 没有返回 batch_id / 上传链接",
                code="MINERU_BAD_RESPONSE",
            )
        return batch_id, str(urls[0])

    async def _upload(
        self,
        client: httpx.AsyncClient,
        upload_url: str,
        data: bytes,
    ) -> None:
        """把文件 PUT 到预签名地址。

        注意：这个地址是对象存储的签名链接，不能带 Authorization，
        带了反而会让签名校验失败。
        """
        response = await self._request(
            client.put(
                upload_url,
                content=data,
                headers={"Content-Type": "application/pdf"},
            ),
            action="上传文件",
        )
        if response.status_code not in (200, 201, 204):
            # 签名链接可能已过期或存储临时故障；重试时会重新申请链接。
            raise RetryableParseError(
                f"MinerU 文件上传失败（HTTP {response.status_code}）",
                code="MINERU_UPLOAD_FAILED",
            )

    async def _wait_for_zip(
        self,
        client: httpx.AsyncClient,
        batch_id: str,
        file_name: str,
    ) -> str:
        """轮询批次状态，返回结果压缩包地址。"""
        url = f"{self._base_url}{_RESULT_PATH.format(batch_id=batch_id)}"
        deadline = time.monotonic() + self._poll_timeout

        while True:
            response = await self._request(
                client.get(url, headers=self._auth_headers()),
                action="查询解析结果",
            )
            data = _payload_data(response, action="查询解析结果")
            item = _pick_result(data.get("extract_result"), file_name)
            state = str(item.get("state") or "").strip().lower()

            if state == "done":
                zip_url = item.get("full_zip_url")
                if not isinstance(zip_url, str) or not zip_url:
                    raise PermanentParseError(
                        "MinerU 说解析完成，但没有返回结果包地址",
                        code="MINERU_BAD_RESPONSE",
                    )
                return zip_url

            if state == "failed":
                reason = item.get("err_msg") or "未知原因"
                raise PermanentParseError(
                    f"MinerU 解析失败：{reason}",
                    code="MINERU_FAILED",
                )

            if state not in _RUNNING_STATES:
                # 未知状态按“还在跑”处理，但记一条日志方便排查接口变更。
                logger.warning(
                    "mineru_unknown_state",
                    batch_id=batch_id,
                )

            if time.monotonic() >= deadline:
                raise RetryableParseError(
                    "MinerU 解析超时，请稍后重试",
                    code="MINERU_TIMEOUT",
                )

            await asyncio.sleep(self._poll_interval)

    async def _download(
        self,
        client: httpx.AsyncClient,
        zip_url: str,
    ) -> bytes:
        response = await self._request(
            client.get(zip_url),
            action="下载结果",
        )
        return response.content

    async def _request(
        self,
        request: Any,
        *,
        action: str,
    ) -> httpx.Response:
        """统一处理网络异常和 HTTP 状态码。"""
        try:
            response = await request
        except httpx.HTTPError as exc:
            raise RetryableParseError(
                f"MinerU {action}时网络异常：{exc}",
                code="MINERU_UNAVAILABLE",
            ) from exc

        if response.status_code in (200, 201, 204):
            return response

        detail = response.text[:200]
        if response.status_code in (401, 403):
            raise PermanentParseError(
                f"MinerU {action}鉴权失败（HTTP {response.status_code}），"
                "请检查 MINERU_TOKEN",
                code="MINERU_AUTH_FAILED",
            )
        if response.status_code == 429 or response.status_code >= 500:
            raise RetryableParseError(
                f"MinerU {action}暂时不可用（HTTP {response.status_code}）："
                f"{detail}",
                code="MINERU_UNAVAILABLE",
            )
        raise PermanentParseError(
            f"MinerU {action}被拒绝（HTTP {response.status_code}）：{detail}",
            code="MINERU_REJECTED",
        )

    def _auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
        }


def _payload_data(
    response: httpx.Response,
    *,
    action: str,
) -> dict[str, Any]:
    """取出 MinerU 响应里的 data，并检查业务错误码。"""
    try:
        payload = response.json()
    except ValueError as exc:
        raise PermanentParseError(
            f"MinerU {action}返回的不是 JSON",
            code="MINERU_BAD_RESPONSE",
        ) from exc

    if not isinstance(payload, dict):
        raise PermanentParseError(
            f"MinerU {action}返回格式异常",
            code="MINERU_BAD_RESPONSE",
        )

    code = payload.get("code")
    if code not in (0, None):
        raise PermanentParseError(
            f"MinerU {action}失败（code={code}）：{payload.get('msg') or ''}",
            code="MINERU_REJECTED",
        )

    data = payload.get("data")
    return data if isinstance(data, dict) else {}


def _pick_result(results: Any, file_name: str) -> dict[str, Any]:
    """从批次结果里找当前文件的那一条。"""
    if not isinstance(results, list):
        return {}
    for item in results:
        if isinstance(item, dict) and item.get("file_name") == file_name:
            return item
    for item in results:
        if isinstance(item, dict):
            return item
    return {}


def _markdown_from_zip(zip_bytes: bytes) -> str:
    """从结果压缩包里取出 full.md。"""
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
            names = [
                name
                for name in archive.namelist()
                if name.lower().endswith("full.md")
            ]
            if not names:
                raise PermanentParseError(
                    "MinerU 结果包里没有 full.md",
                    code="MINERU_NO_MARKDOWN",
                )
            # 多层目录时取路径最短的那个。
            raw = archive.read(min(names, key=len))
    except zipfile.BadZipFile as exc:
        raise PermanentParseError(
            "MinerU 返回的结果包已损坏",
            code="MINERU_BAD_ZIP",
        ) from exc

    return raw.decode("utf-8", errors="replace")
