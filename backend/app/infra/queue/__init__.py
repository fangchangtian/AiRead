"""任务队列 infra 层的公共出口。

    build_ingest_queue    # 工厂：settings.queue → 具体实现
    InMemoryIngestQueue   # 测试用内存实现
    ManagedIngestQueue    # 带 start / aclose 的实现协议
"""

from app.infra.queue.factory import (
    ManagedIngestQueue,
    build_ingest_queue,
)
from app.infra.queue.memory import InMemoryIngestQueue

__all__ = [
    "ManagedIngestQueue",
    "InMemoryIngestQueue",
    "build_ingest_queue",
]
