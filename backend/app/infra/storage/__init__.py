"""对象存储 infra 层的公共出口。

对外只暴露三样东西：

    build_object_storage   # 工厂：settings.storage → 具体实现
    InMemoryObjectStorage  # 测试用内存实现
    ManagedObjectStorage   # 带 start / aclose 的实现协议

`S3ObjectStorage` 故意不在这里 import：它依赖 aioboto3，
只有真正选择 s3 后端时才应该加载（见 factory.py 的延迟 import）。
"""

from app.infra.storage.factory import (
    ManagedObjectStorage,
    build_object_storage,
)
from app.infra.storage.memory import InMemoryObjectStorage

__all__ = [
    "ManagedObjectStorage",
    "InMemoryObjectStorage",
    "build_object_storage",
]
