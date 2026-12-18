"""books 的端口。

本文件只声明 service 需要的能力，具体实现（S3/OSS/MinIO、Redis/Celery/Arq）
由 infra 注入。service 不 import 任何云厂商 SDK。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True, slots=True)
class UploadTarget:
    """预签名 PUT 凭证。"""

    url: str
    method: str
    headers: dict[str, str] = field(default_factory=dict)
    expires_at: datetime | None = None
    max_size: int = 0


@dataclass(frozen=True, slots=True)
class ObjectInfo:
    """对象存储中已落盘文件的真实元信息。

    `sha256` 必须是对对象内容重新计算的结果，不能复用客户端声明。
    """

    size: int
    sha256: str


class ObjectStorage(Protocol):
    """对象存储端口。"""

    async def presign_put(
        self,
        *,
        key: str,
        content_type: str,
        expires_in: int,
        max_size: int,
    ) -> UploadTarget:
        """生成 PUT 预签名 URL。"""
        ...

    async def inspect(self, *, key: str) -> ObjectInfo | None:
        """读取对象并重算 size / sha256；对象不存在返回 None。"""
        ...

    async def put(
        self,
        *,
        key: str,
        data: bytes,
        content_type: str,
    ) -> None:
        """服务端代传（仅小文件兜底使用）。"""
        ...

    async def delete(self, *, key: str) -> None:
        """删除对象；对象不存在时应静默成功。"""
        ...

    async def presign_get(self, *, key: str, expires_in: int) -> str:
        """生成 GET 预签名 URL（原文阅读器用）。"""
        ...

    async def get(self, *, key: str) -> bytes | None:
        """读取对象内容（worker 解析原文件用）；对象不存在返回 None。

        只给后台 worker 用：HTTP 侧读原文走 `presign_get`，
        避免大文件经应用进程中转。
        """
        ...


class IngestQueue(Protocol):
    """解析任务队列端口。"""

    async def enqueue(
        self,
        *,
        job_id: str,
        book_id: str,
        job_type: str,
        mode: str,
    ) -> None:
        """把已落库的 job 投递给 worker。失败应抛异常，由 service 回滚状态。"""
        ...
