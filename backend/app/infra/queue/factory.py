"""任务队列工厂：把配置翻译成具体的 IngestQueue 实现。

和 storage 一样，这里是 infra 层唯一知道“后端名字”的地方；
service 只认 `app.modules.books.ports.IngestQueue`。
"""

from __future__ import annotations

from typing import Protocol

from app.core.settings import QueueSettings
from app.infra.queue.memory import InMemoryIngestQueue
from app.modules.books.ports import IngestQueue


class ManagedIngestQueue(IngestQueue, Protocol):
    """IngestQueue + 应用生命周期方法（给 lifespan 用）。"""

    async def start(self) -> None:
        """启动时校验可用性（例如 ping Redis）。"""
        ...

    async def aclose(self) -> None:
        """应用关闭时释放连接。"""
        ...


def build_ingest_queue(cfg: QueueSettings) -> ManagedIngestQueue:
    """按 `settings.queue.backend` 创建实现。

    - `memory`：消息只存在进程内，没有 worker 消费（本地开发 / 测试）；
    - `redis`：Redis Stream，worker 用消费组读取。
    """
    backend = (cfg.backend or "").strip().lower()

    if backend == "memory":
        return InMemoryIngestQueue()

    if backend == "redis":
        if not cfg.redis_url:
            raise ValueError("QUEUE_BACKEND=redis 时必须提供 QUEUE_REDIS_URL")

        # 延迟 import：memory 后端不依赖 redis 包。
        from app.infra.queue.redis_stream import RedisStreamIngestQueue

        return RedisStreamIngestQueue(
            redis_url=cfg.redis_url,
            stream=cfg.stream,
            maxlen=cfg.maxlen,
        )

    raise ValueError(
        f"未知的 QUEUE_BACKEND={cfg.backend!r}，可选值：memory / redis"
    )
