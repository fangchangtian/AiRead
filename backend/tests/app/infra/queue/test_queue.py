"""任务队列 infra 测试：内存实现 + Redis Stream 实现（用假 Redis）。"""

from __future__ import annotations

import pytest
from structlog.contextvars import bound_contextvars

from app.infra.queue.memory import InMemoryIngestQueue
from app.infra.queue.redis_stream import RedisStreamIngestQueue

pytestmark = pytest.mark.asyncio


# --------------------------------------------------------------------------- #
# 内存实现
# --------------------------------------------------------------------------- #

async def test_memory_queue_records_message():
    queue = InMemoryIngestQueue()

    await queue.enqueue(
        job_id="job_1",
        book_id="book_1",
        job_type="ingest",
        mode="resume",
    )

    expected = [
        {
            "job_id": "job_1",
            "book_id": "book_1",
            "job_type": "ingest",
            "mode": "resume",
        }
    ]
    assert queue.messages == expected

    # drain 取出并清空
    assert queue.drain() == expected
    assert queue.messages == []
    await queue.aclose()


async def test_memory_queue_can_simulate_failure():
    queue = InMemoryIngestQueue()
    queue.fail_next = True

    with pytest.raises(RuntimeError):
        await queue.enqueue(
            job_id="job_1",
            book_id="book_1",
            job_type="ingest",
            mode="resume",
        )
    # 失败一次后自动恢复，且没有留下半条消息
    assert queue.messages == []
    assert queue.fail_next is False


# --------------------------------------------------------------------------- #
# Redis Stream 实现
# --------------------------------------------------------------------------- #

class _FakeRedis:
    def __init__(self, message_id: str | None = "1-0") -> None:
        self.message_id = message_id
        self.added: list[tuple[str, dict, int, bool]] = []
        self.pinged = 0
        self.closed = False

    async def ping(self) -> bool:
        self.pinged += 1
        return True

    async def xadd(
        self,
        stream: str,
        fields: dict,
        maxlen: int | None = None,
        approximate: bool = False,
    ) -> str | None:
        self.added.append((stream, fields, maxlen, approximate))
        return self.message_id

    async def aclose(self) -> None:
        self.closed = True


async def test_redis_queue_enqueues_all_fields():
    redis = _FakeRedis()
    queue = RedisStreamIngestQueue(
        redis_url="redis://unused",
        stream="books:ingest",
        maxlen=1000,
        redis_client=redis,
    )

    await queue.start()
    assert redis.pinged == 1

    await queue.enqueue(
        job_id="job_1",
        book_id="book_1",
        job_type="reingest",
        mode="full",
    )
    generated_trace = redis.added[0][1]["trace_id"]
    assert len(generated_trace) == 32
    assert int(generated_trace, 16) >= 0

    assert redis.added == [
        (
            "books:ingest",
            {
                "job_id": "job_1",
                "book_id": "book_1",
                "job_type": "reingest",
                "mode": "full",
                "trace_id": generated_trace,
            },
            1000,
            True,
        )
    ]

    await queue.aclose()
    assert redis.closed is True


async def test_redis_queue_preserves_request_correlation():
    redis = _FakeRedis()
    queue = RedisStreamIngestQueue(redis_url="redis://unused", stream="books:ingest", redis_client=redis)
    with bound_contextvars(request_id="req-existing", trace_id="trace-existing"):
        await queue.enqueue(job_id="job", book_id="book", job_type="ingest", mode="resume")

    fields = redis.added[0][1]
    assert fields["request_id"] == "req-existing"
    assert fields["trace_id"] == "trace-existing"


async def test_redis_queue_raises_when_xadd_returns_none():
    """投递失败必须抛异常，service 才能把 job 标成 failed 并返回 503。"""
    redis = _FakeRedis(message_id=None)
    queue = RedisStreamIngestQueue(
        redis_url="redis://unused",
        stream="books:ingest",
        redis_client=redis,
    )

    with pytest.raises(RuntimeError):
        await queue.enqueue(
            job_id="job_1",
            book_id="book_1",
            job_type="ingest",
            mode="resume",
        )
