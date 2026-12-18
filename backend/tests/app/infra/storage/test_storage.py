"""对象存储 infra 测试：内存实现 + S3 实现（用假 session，不需要 SDK）。"""

from __future__ import annotations

import hashlib

import pytest

from app.infra.storage.memory import InMemoryObjectStorage
from app.infra.storage.s3 import S3ObjectStorage

pytestmark = pytest.mark.asyncio


# --------------------------------------------------------------------------- #
# 内存实现
# --------------------------------------------------------------------------- #

async def test_memory_storage_roundtrip():
    storage = InMemoryObjectStorage()
    await storage.start()

    target = await storage.presign_put(
        key="books/u1/a.pdf",
        content_type="application/pdf",
        expires_in=900,
        max_size=100 * 1024 * 1024,
    )
    assert target.url == "memory://books/u1/a.pdf"
    assert target.headers == {"Content-Type": "application/pdf"}
    assert target.expires_at is not None

    await storage.put(
        key="books/u1/a.pdf",
        data=b"hello",
        content_type="text/plain",
    )
    info = await storage.inspect(key="books/u1/a.pdf")
    assert info is not None
    assert info.size == 5
    assert info.sha256 == hashlib.sha256(b"hello").hexdigest()

    assert await storage.get(key="books/u1/a.pdf") == b"hello"
    assert await storage.get(key="books/u1/missing.pdf") is None

    await storage.delete(key="books/u1/a.pdf")
    assert await storage.inspect(key="books/u1/a.pdf") is None
    assert await storage.get(key="books/u1/a.pdf") is None

    # 删除不存在的对象：静默成功（协议要求）
    await storage.delete(key="books/u1/nope.pdf")

    assert await storage.presign_get(
        key="books/u1/a.pdf", expires_in=60
    ) == "memory://books/u1/a.pdf?expires_in=60"

    await storage.aclose()


# --------------------------------------------------------------------------- #
# S3 实现：fake session / client
# --------------------------------------------------------------------------- #

class _FakeBody:
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def iter_chunks(self, chunk_size: int):
        for start in range(0, len(self._data), chunk_size):
            yield self._data[start : start + chunk_size]


class _FakeNotFound(Exception):
    """模拟 botocore 的 ClientError（只带 response 字段）。"""

    response = {"Error": {"Code": "NoSuchKey"}}


class _FakeS3Client:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.presigned: list[tuple[str, dict, int]] = []
        self.deleted: list[str] = []

    async def get_object(self, *, Bucket: str, Key: str):
        if Key not in self.objects:
            raise _FakeNotFound()
        return {"Body": _FakeBody(self.objects[Key])}

    async def put_object(
        self,
        *,
        Bucket: str,
        Key: str,
        Body: bytes,
        ContentType: str,
    ) -> None:
        assert ContentType
        self.objects[Key] = bytes(Body)

    async def delete_object(self, *, Bucket: str, Key: str) -> None:
        self.deleted.append(Key)
        self.objects.pop(Key, None)

    async def generate_presigned_url(
        self, operation: str, Params: dict, ExpiresIn: int
    ) -> str:
        self.presigned.append((operation, Params, ExpiresIn))
        return f"https://fake.local/{Params['Key']}?op={operation}"


class _FakeClientCM:
    def __init__(self, client: _FakeS3Client) -> None:
        self._client = client

    async def __aenter__(self) -> _FakeS3Client:
        return self._client

    async def __aexit__(self, *exc_info) -> bool:
        return False


class _FakeSession:
    def __init__(self, client: _FakeS3Client) -> None:
        self._client = client
        self.calls: list[tuple[str, dict]] = []

    def client(self, service_name: str, **kwargs) -> _FakeClientCM:
        self.calls.append((service_name, kwargs))
        return _FakeClientCM(self._client)


def _build_s3() -> tuple[S3ObjectStorage, _FakeS3Client, _FakeSession]:
    client = _FakeS3Client()
    session = _FakeSession(client)
    storage = S3ObjectStorage(
        bucket="ai-read-books",
        endpoint_url="http://127.0.0.1:9000",
        secure=False,
        session=session,
    )
    return storage, client, session


async def test_s3_presign_put_returns_content_type_header():
    storage, _client, session = _build_s3()

    target = await storage.presign_put(
        key="books/u1/a.pdf",
        content_type="application/pdf",
        expires_in=900,
        max_size=104857600,
    )

    assert target.url.endswith("op=put_object")
    assert target.method == "PUT"
    # 客户端必须带同样的 Content-Type，否则 S3 签名不匹配
    assert target.headers == {"Content-Type": "application/pdf"}
    assert target.max_size == 104857600
    assert target.expires_at is not None

    # 连接参数来自配置
    assert session.calls == [
        ("s3", {"use_ssl": False, "endpoint_url": "http://127.0.0.1:9000"})
    ]


async def test_s3_put_inspect_delete():
    storage, client, _session = _build_s3()

    await storage.put(
        key="books/u1/a.pdf",
        data=b"hello world",
        content_type="text/plain",
    )
    info = await storage.inspect(key="books/u1/a.pdf")
    assert info is not None
    assert info.size == 11
    assert info.sha256 == hashlib.sha256(b"hello world").hexdigest()

    # 不存在 → None，而不是抛异常
    assert await storage.inspect(key="books/u1/missing.pdf") is None

    await storage.delete(key="books/u1/a.pdf")
    assert client.deleted == ["books/u1/a.pdf"]
    assert await storage.inspect(key="books/u1/a.pdf") is None


async def test_s3_inspect_rehashes_whole_object():
    """inspect 必须重新算，而不是信任客户端/对象元数据。"""
    storage, client, _session = _build_s3()
    client.objects["k"] = b"x" * (3 * 1024 * 1024 + 7)  # 跨多个 chunk

    info = await storage.inspect(key="k")
    assert info is not None
    assert info.size == 3 * 1024 * 1024 + 7
    assert info.sha256 == hashlib.sha256(client.objects["k"]).hexdigest()


async def test_s3_get_returns_content_or_none():
    """worker 读原文件：有对象返回完整字节，没有返回 None。"""
    storage, client, _session = _build_s3()
    client.objects["books/u1/a.pdf"] = b"hello world"

    assert await storage.get(key="books/u1/a.pdf") == b"hello world"
    # 不存在 → None，而不是抛异常（和 inspect 行为一致）
    assert await storage.get(key="books/u1/missing.pdf") is None


async def test_s3_get_reads_multiple_chunks():
    """get 必须按 chunk 读完整，而不是只拿到第一块。"""
    storage, client, _session = _build_s3()
    payload = b"x" * (2 * 1024 * 1024 + 3)
    client.objects["k"] = payload

    assert await storage.get(key="k") == payload


async def test_s3_presign_get():
    storage, _client, _session = _build_s3()
    url = await storage.presign_get(key="books/u1/a.pdf", expires_in=60)
    assert url.endswith("op=get_object")
