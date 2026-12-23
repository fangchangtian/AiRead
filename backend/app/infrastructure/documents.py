"""Fixed-provider adapters. Never include provider bodies or signed URLs in errors."""

import asyncio
import io
import json
import math
import re
import zipfile

import httpx
from pydantic import SecretStr

from app.shared.exceptions import DependencyUnavailable


class ProviderFailure(DependencyUnavailable):
    message = "文档处理服务暂时不可用"


class DashScope:
    model = "text-embedding-v3"
    dimension = 1024

    def __init__(self, client: httpx.AsyncClient, key: SecretStr):
        self.client = client
        self.key = key

    async def embed(self, texts):
        result = []
        for start in range(0, len(texts), 10):
            batch = list(texts[start : start + 10])
            if any(not t.strip() or len(t.encode()) > 8100 for t in batch):
                raise ProviderFailure("向量输入长度异常")
            try:
                r = await self.client.post(
                    "https://dashscope.aliyuncs.com/compatible-mode/v1/embeddings",
                    headers={"Authorization": "Bearer " + self.key.get_secret_value()},
                    json={
                        "model": self.model,
                        "dimensions": self.dimension,
                        "input": batch,
                        "encoding_format": "float",
                    },
                    timeout=20,
                    follow_redirects=False,
                )
                r.raise_for_status()
                rows = sorted(r.json()["data"], key=lambda row: row["index"])
                if [row["index"] for row in rows] != list(range(len(batch))):
                    raise ValueError()
                for row in rows:
                    v = [float(n) for n in row["embedding"]]
                    if (
                        len(v) != self.dimension
                        or not any(v)
                        or not all(map(math.isfinite, v))
                    ):
                        raise ValueError()
                    result.append(v)
            except (httpx.HTTPError, ValueError, KeyError, TypeError, OverflowError):
                raise ProviderFailure("DashScope 向量请求失败") from None
        return result


def _storage(url):
    parsed = httpx.URL(url)
    if (
        parsed.scheme != "https"
        or parsed.userinfo
        or parsed.port not in (None, 443)
        or not parsed.host.endswith(
            (".aliyuncs.com", ".mineru.net", ".openxlab.org.cn", ".myqcloud.com")
        )
    ):
        raise ProviderFailure("解析服务返回了不受信任的存储地址")
    return parsed


def _content(archive):
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        files = [
            i
            for i in z.infolist()
            if i.filename.endswith("_content_list.json")
            or i.filename.split("/")[-1] == "content_list.json"
        ]
        if len(files) != 1 or files[0].file_size > 16 * 1024**2:
            raise ProviderFailure("未找到可定位的解析结果")
        rows = json.loads(z.read(files[0]))
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ProviderFailure()
        return rows


class MinerU:
    base = "https://mineru.net/api/v4"

    def __init__(self, client: httpx.AsyncClient, key: SecretStr):
        self.client = client
        self.key = key

    async def _api(self, method, path, **kwargs):
        r = await self.client.request(
            method,
            self.base + path,
            headers={"Authorization": "Bearer " + self.key.get_secret_value()},
            follow_redirects=False,
            timeout=20,
            **kwargs,
        )
        r.raise_for_status()
        value = r.json()
        if value["code"] != 0:
            raise ProviderFailure("MinerU 未接受解析请求")
        return value["data"]

    async def extract(self, data):
        try:
            async with asyncio.timeout(180):
                batch = await self._api(
                    "POST",
                    "/file-urls/batch",
                    json={
                        "files": [{"name": "document.pdf", "is_ocr": True}],
                        "model_version": "pipeline",
                        "language": "ch",
                        "enable_table": True,
                        "enable_formula": True,
                    },
                )
                token = batch["batch_id"]
                if not re.fullmatch(r"[a-zA-Z0-9_-]+", token):
                    raise ProviderFailure()
                put = await self.client.put(
                    _storage(batch["file_urls"][0]),
                    content=data,
                    follow_redirects=False,
                    timeout=45,
                )
                put.raise_for_status()
                while True:
                    await asyncio.sleep(2)
                    status = await self._api("GET", "/extract-results/batch/" + token)
                    [item] = status["extract_result"]
                    if item.get("file_name", "document.pdf") != "document.pdf":
                        raise ProviderFailure()
                    if item["state"] == "failed":
                        raise ProviderFailure("MinerU 解析失败")
                    if item["state"] == "done":
                        break
                async with self.client.stream(
                    "GET",
                    _storage(item["full_zip_url"]),
                    timeout=35,
                    follow_redirects=False,
                ) as r:
                    r.raise_for_status()
                    archive = bytearray()
                    async for part in r.aiter_bytes(65536):
                        if len(archive) + len(part) > 32 * 1024**2:
                            raise ProviderFailure("解析结果包过大")
                        archive.extend(part)
                return await asyncio.to_thread(_content, archive)
        except (
            httpx.HTTPError,
            httpx.InvalidURL,
            TimeoutError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            zipfile.BadZipFile,
        ):
            raise ProviderFailure("MinerU 解析服务异常") from None
