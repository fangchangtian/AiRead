"""S3 兼容对象存储实现（MinIO / 阿里云 OSS / AWS S3）。

依赖：`pip install aioboto3`（延迟 import，没装时其它后端仍可运行）。

为什么用 aioboto3 而不是 boto3：
`BookService` 是 async 的，boto3 是同步 IO，会把事件循环卡住；
aioboto3 把 botocore 的调用包装成异步，接口几乎一样。

实现要点（都是踩过坑的地方）：
1. 每次操作 `async with session.client(...)`，用完即关，避免长连接泄漏；
2. `inspect` 必须把对象流式读一遍重算 sha256（协议要求“不能信客户端声明”），
   按 1MB 分块，内存占用恒定；
3. 预签名 PUT 的 `max_size` 在 S3 侧**无法强制**（要用 POST Policy 才能限制
   大小），这里只把上限回给客户端，真正的校验在 `complete_upload` 调 inspect 时做；
4. 预签名时把 `ContentType` 写进了签名，客户端 PUT 必须带同样的
   `Content-Type`，否则 403 SignatureDoesNotMatch —— 所以 headers 要回传。
"""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from ai_read_harness.exceptions import StorageError
from app.modules.books.ports import ObjectInfo, UploadTarget

# 流式重算 sha256 时的分块大小：1MB。
_CHUNK_SIZE = 1024 * 1024

# S3 / MinIO 在对象不存在时可能返回的错误码。
_NOT_FOUND_CODES = frozenset({"NoSuchKey", "NotFound", "404"})
_DENIED_CODES = frozenset({"AccessDenied", "InvalidAccessKeyId", "SignatureDoesNotMatch", "403", "401"})


class ObjectStorageAccessDenied(StorageError):
    code = "STORAGE_ACCESS_DENIED"


def _is_not_found(exc: Exception) -> bool:
    """从 botocore 的 ClientError 里判断“对象不存在”。

    这里不 import botocore.exceptions，是为了让本模块在没装 aioboto3 的机器上
    也能被 import / 被测试替身使用；只做鸭子类型判断：
    `exc.response["Error"]["Code"]`。
    """
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return False
    error = response.get("Error") or {}
    return str(error.get("Code", "")) in _NOT_FOUND_CODES


class S3ObjectStorage:
    """ObjectStorage 的 S3 兼容实现。"""

    def __init__(
        self,
        *,
        bucket: str,
        access_key: str | None = None,
        secret_key: str | None = None,
        region: str = "us-east-1",
        endpoint_url: str | None = None,
        secure: bool = True,
        session: Any = None,
    ) -> None:
        """参数含义：

        bucket：桶名，必须提前创建好（对象存储不会替你建桶）。
        endpoint_url：MinIO / OSS 的自定义地址；AWS 留空即可。
        secure：是否走 HTTPS。本地 MinIO 通常是 http，要传 False。
        session：测试时可注入假 session；不传就懒加载 aioboto3。
        """
        if not bucket:
            raise ValueError("对象存储 bucket 不能为空")

        self._bucket = bucket
        self._endpoint_url = endpoint_url
        self._secure = secure

        if session is None:
            try:
                import aioboto3
            except ImportError as exc:  # pragma: no cover - 取决于是否安装 SDK
                raise RuntimeError(
                    "使用 S3 对象存储需要先安装 aioboto3：pip install aioboto3"
                ) from exc

            session = aioboto3.Session(
                aws_access_key_id=access_key,
                aws_secret_access_key=secret_key,
                region_name=region,
            )

        self._session = session

    async def start(self) -> None:
        """应用启动钩子。

        这里不主动 `head_bucket`：部分 S3 兼容服务在只有读写权限、没有
        ListBucket 权限时会返回 403，会把“配置正确”误判成启动失败。
        桶名 / 凭据错误会在第一次真实调用时暴露。
        """
        return None

    async def aclose(self) -> None:
        """应用关闭钩子。

        客户端都在 `_client()` 的 `async with` 里关闭了，session 本身无需关闭，
        所以这里是空操作；保留该方法是为了和 queue / memory 实现统一生命周期。
        """
        return None

    @asynccontextmanager
    async def _client(self) -> AsyncIterator[Any]:
        """创建一个 S3 client，用完自动关闭。"""
        kwargs: dict[str, Any] = {"use_ssl": self._secure}
        if self._endpoint_url:
            kwargs["endpoint_url"] = self._endpoint_url
        async with self._session.client("s3", **kwargs) as client:
            yield client

    async def presign_put(
        self,
        *,
        key: str,
        content_type: str,
        expires_in: int,
        max_size: int,
    ) -> UploadTarget:
        """生成 PUT 预签名 URL。

        `max_size` 无法通过 S3 预签名 PUT 强制，只是回传给客户端的提示；
        真正的完整性校验在 `complete_upload` 里通过 `inspect` 完成。
        """
        async with self._client() as client:
            # 注意：aioboto3 的 generate_presigned_url 是协程（不是同步方法），必须 await。
            url = await client.generate_presigned_url(
                "put_object",
                Params={
                    "Bucket": self._bucket,
                    "Key": key,
                    "ContentType": content_type,
                },
                ExpiresIn=expires_in,
            )

        return UploadTarget(
            url=url,
            method="PUT",
            # 客户端 PUT 时必须带同样的 Content-Type，否则签名不匹配。
            headers={"Content-Type": content_type},
            expires_at=datetime.now(UTC) + timedelta(seconds=expires_in),
            max_size=max_size,
        )

    async def inspect(self, *, key: str) -> ObjectInfo | None:
        """流式读取对象，重算 size 与 sha256；对象不存在返回 None。"""
        async with self._client() as client:
            try:
                obj = await client.get_object(Bucket=self._bucket, Key=key)
            except Exception as exc:
                if _is_not_found(exc):
                    return None
                raise

            hasher = hashlib.sha256()
            size = 0
            async for chunk in obj["Body"].iter_chunks(_CHUNK_SIZE):
                hasher.update(chunk)
                size += len(chunk)

        return ObjectInfo(size=size, sha256=hasher.hexdigest())

    async def get(self, *, key: str) -> bytes | None:
        """读取整个对象；对象不存在返回 None。

        只给后台 worker 解析原文件用。和 `inspect` 一样是流式读取，
        但这里要把内容留在内存里交给解析器：当前上传上限 100MB，
        跑多个 worker 时请把并发数算进内存预算；再大的文件后续可改成
        “下载到临时文件”的接口。
        """
        async with self._client() as client:
            try:
                obj = await client.get_object(Bucket=self._bucket, Key=key)
            except Exception as exc:
                if _is_not_found(exc):
                    return None
                response = getattr(exc, "response", None)
                if isinstance(response, dict):
                    code = str((response.get("Error") or {}).get("Code", ""))
                    if code in _DENIED_CODES:
                        raise ObjectStorageAccessDenied() from exc
                raise

            content = bytearray()
            async for chunk in obj["Body"].iter_chunks(_CHUNK_SIZE):
                content.extend(chunk)

        return bytes(content)

    async def put(
        self,
        *,
        key: str,
        data: bytes,
        content_type: str,
    ) -> None:
        """服务端代传（仅小文件兜底使用）。"""
        async with self._client() as client:
            await client.put_object(
                Bucket=self._bucket,
                Key=key,
                Body=data,
                ContentType=content_type,
            )

    async def delete(self, *, key: str) -> None:
        """删除对象。

        S3 的 DeleteObject 本身是幂等的：对象不存在也返回 204，
        所以不需要额外判断。
        """
        async with self._client() as client:
            await client.delete_object(Bucket=self._bucket, Key=key)

    async def presign_get(self, *, key: str, expires_in: int) -> str:
        """生成 GET 预签名 URL（原文阅读器用）。"""
        async with self._client() as client:
            # 同上：aioboto3 里这个方法返回协程，必须 await。
            return await client.generate_presigned_url(
                "get_object",
                Params={"Bucket": self._bucket, "Key": key},
                ExpiresIn=expires_in,
            )
