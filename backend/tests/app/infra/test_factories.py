"""infra 工厂测试：配置 → 实现的映射，以及非法配置的报错。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.infra.queue import build_ingest_queue
from app.infra.queue.memory import InMemoryIngestQueue
from app.infra.storage import build_object_storage
from app.infra.storage.memory import InMemoryObjectStorage

# --------------------------------------------------------------------------- #
# 对象存储
# --------------------------------------------------------------------------- #

def test_storage_factory_builds_memory_backend():
    storage = build_object_storage(SimpleNamespace(backend="memory"))
    assert isinstance(storage, InMemoryObjectStorage)


def test_storage_factory_rejects_unknown_backend():
    with pytest.raises(ValueError, match="STORAGE_BACKEND"):
        build_object_storage(SimpleNamespace(backend="ftp"))


def test_s3_backend_requires_bucket():
    cfg = SimpleNamespace(
        backend="s3",
        bucket="",
        endpoint=None,
        access_key=None,
        secret_key=None,
        region="us-east-1",
        secure=True,
    )
    with pytest.raises(ValueError, match="STORAGE_BUCKET"):
        build_object_storage(cfg)


def test_minio_backend_requires_endpoint():
    cfg = SimpleNamespace(
        backend="minio",
        bucket="ai-read-books",
        endpoint=None,
        access_key=None,
        secret_key=None,
        region="us-east-1",
        secure=False,
    )
    with pytest.raises(ValueError, match="STORAGE_ENDPOINT"):
        build_object_storage(cfg)


# --------------------------------------------------------------------------- #
# 任务队列
# --------------------------------------------------------------------------- #

def test_queue_factory_builds_memory_backend():
    queue = build_ingest_queue(SimpleNamespace(backend="memory"))
    assert isinstance(queue, InMemoryIngestQueue)


def test_queue_factory_rejects_unknown_backend():
    with pytest.raises(ValueError, match="QUEUE_BACKEND"):
        build_ingest_queue(SimpleNamespace(backend="kafka"))


def test_redis_backend_requires_url():
    cfg = SimpleNamespace(
        backend="redis",
        redis_url="",
        stream="books:ingest",
        maxlen=1000,
    )
    with pytest.raises(ValueError, match="QUEUE_REDIS_URL"):
        build_ingest_queue(cfg)
