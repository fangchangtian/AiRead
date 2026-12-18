"""内存版对象存储：给单元测试 / 没有 MinIO 的本地环境用。

它完整实现了 `app.modules.books.ports.ObjectStorage` 的六个方法，
但**不持久化**：进程退出后文件全丢；`presign_put` 返回的 `memory://...`
也不是浏览器能直接 PUT 的地址，所以只能配合 service 的 multipart 兜底流程
或单元测试使用。生产 / 真实联调请用 S3ObjectStorage。
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

from app.modules.books.ports import ObjectInfo, UploadTarget


class InMemoryObjectStorage:
    """用 dict 存对象内容。

    `objects` 故意公开：测试里可以直接 `storage.objects["key"]` 断言落盘结果，
    不必再绕一层查询接口。
    """

    def __init__(self) -> None:
        # key -> (内容, content_type)
        self.objects: dict[str, tuple[bytes, str]] = {}

    async def start(self) -> None:
        """生命周期钩子，内存实现无事可做。"""
        return None

    async def aclose(self) -> None:
        """生命周期钩子：保留对象内容，方便测试结束后断言。"""
        return None

    async def presign_put(
        self,
        *,
        key: str,
        content_type: str,
        expires_in: int,
        max_size: int,
    ) -> UploadTarget:
        """返回一个假的预签名地址。

        注意：`memory://` 只在测试里有意义。service 会原样把这个 URL 交给
        客户端，所以真正需要“客户端直传”时请换 s3 后端。
        """
        return UploadTarget(
            url=f"memory://{key}",
            method="PUT",
            # 和 S3 一样把 Content-Type 回给客户端，保持两边行为一致。
            headers={"Content-Type": content_type},
            expires_at=datetime.now(UTC) + timedelta(seconds=expires_in),
            max_size=max_size,
        )

    async def inspect(self, *, key: str) -> ObjectInfo | None:
        """重算大小和 sha256；对象不存在返回 None（与协议一致）。"""
        stored = self.objects.get(key)
        if stored is None:
            return None
        data, _content_type = stored
        return ObjectInfo(
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
        )

    async def put(
        self,
        *,
        key: str,
        data: bytes,
        content_type: str,
    ) -> None:
        """服务端代传（小文件兜底）。"""
        self.objects[key] = (bytes(data), content_type)

    async def get(self, *, key: str) -> bytes | None:
        """读取对象内容；不存在返回 None（与协议一致）。"""
        stored = self.objects.get(key)
        if stored is None:
            return None
        data, _content_type = stored
        return data

    async def delete(self, *, key: str) -> None:
        """删除对象；不存在时静默成功（协议要求）。"""
        self.objects.pop(key, None)

    async def presign_get(self, *, key: str, expires_in: int) -> str:
        """返回假下载地址（不校验对象是否存在，和 S3 的签名行为一致）。"""
        return f"memory://{key}?expires_in={expires_in}"
