"""对象存储工厂：把配置翻译成具体的 ObjectStorage 实现。

这里是整个 infra 层唯一知道“后端名字”的地方；
service / router 只认 `app.modules.books.ports.ObjectStorage` 协议，
所以以后换成 OSS、MinIO、甚至自研存储，只改这个文件。

注意：`s3.py` 是**延迟 import** 的。这样没装 aioboto3 的机器
（比如只跑单测、或者用 memory 后端的开发机）仍然能正常启动。
"""

from __future__ import annotations

from typing import Protocol

from app.core.settings import StorageSettings
from app.infra.storage.memory import InMemoryObjectStorage
from app.modules.books.ports import ObjectStorage


class ManagedObjectStorage(ObjectStorage, Protocol):
    """ObjectStorage + 应用生命周期方法。

    service 只依赖 `ObjectStorage`（六个存取方法）；
    `start` / `aclose` 是给 app lifespan 用的，故意不放进业务协议里，
    避免业务层被迫关心“连接怎么关”。
    """

    async def start(self) -> None:
        """启动时初始化（建连接、预热、校验配置）。"""
        ...

    async def aclose(self) -> None:
        """应用关闭时释放资源。"""
        ...


def build_object_storage(cfg: StorageSettings) -> ManagedObjectStorage:
    """按 `settings.storage.backend` 创建实现。

    支持：
    - `memory`：内存实现，重启即丢，仅本地开发 / 测试；
    - `s3` / `minio` / `oss`：S3 兼容实现（同一个类，别名只是为了配置可读）。
    """
    backend = (cfg.backend or "").strip().lower()

    if backend == "memory":
        return InMemoryObjectStorage()

    if backend in {"s3", "minio", "oss"}:
        if not cfg.bucket:
            raise ValueError("STORAGE_BUCKET 不能为空")
        if backend in {"minio", "oss"} and not cfg.endpoint:
            raise ValueError(
                f"STORAGE_BACKEND={backend} 时必须提供 STORAGE_ENDPOINT"
            )

        # 延迟 import：没装 aioboto3 时，memory 后端不受影响。
        from app.infra.storage.s3 import S3ObjectStorage

        return S3ObjectStorage(
            bucket=cfg.bucket,
            access_key=cfg.access_key,
            secret_key=cfg.secret_key,
            region=cfg.region,
            endpoint_url=cfg.endpoint,
            secure=cfg.secure,
        )

    raise ValueError(
        f"未知的 STORAGE_BACKEND={cfg.backend!r}，"
        "可选值：memory / s3 / minio / oss"
    )
