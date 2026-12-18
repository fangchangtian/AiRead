"""Redis Stream 消费端测试（用假 Redis，不依赖真实服务）。"""

from __future__ import annotations

import pytest
from redis.exceptions import ResponseError

from app.infra.queue.stream_consumer import (
    RedisStreamConsumer,
    StreamMessage,
)

pytestmark = pytest.mark.asyncio


async def test_claim_uses_redis5_commands_and_advances_the_pending_scan():
    from unittest.mock import AsyncMock

    redis = _FakeRedis()
    redis.xpending_range = AsyncMock(side_effect=[
        [
            {"message_id": "1-0", "time_since_delivered": 1, "times_delivered": 1},
            {"message_id": "2-0", "time_since_delivered": 100, "times_delivered": 2},
            {"message_id": "2-1", "time_since_delivered": 100, "times_delivered": 3},
        ],
        [{"message_id": "2-1", "time_since_delivered": 100, "times_delivered": 3}],
    ])
    redis.xclaim = AsyncMock(side_effect=[
        [("2-0", {"job_id": "job_2"})],
        [("2-1", {"job_id": "job_3"})],
    ])
    consumer = _build(redis)

    assert await consumer.claim_idle(count=1, idle_ms=10) == [
        StreamMessage("2-0", {"job_id": "job_2"}, deliveries=3),
    ]
    assert await consumer.claim_idle(count=1, idle_ms=10) == [
        StreamMessage("2-1", {"job_id": "job_3"}, deliveries=4),
    ]
    assert redis.xpending_range.await_args.args[2] == "2-1"


class _FakeRedis:
    def __init__(self) -> None:
        self.pinged = 0
        self.groups: list[dict] = []
        self.reads: list[dict] = []
        self.acked: list[tuple[str, str, str]] = []
        self.closed = False
        self.group_error: Exception | None = None
        self.read_response: list | None = None

    async def ping(self) -> bool:
        self.pinged += 1
        return True

    async def xgroup_create(
        self,
        stream: str,
        group: str,
        *,
        id: str,
        mkstream: bool,
    ) -> bool:
        self.groups.append(
            {
                "stream": stream,
                "group": group,
                "id": id,
                "mkstream": mkstream,
            }
        )
        if self.group_error is not None:
            raise self.group_error
        return True

    async def xreadgroup(
        self,
        *,
        groupname: str,
        consumername: str,
        streams: dict,
        count: int,
        block: int,
    ) -> list | None:
        self.reads.append(
            {
                "groupname": groupname,
                "consumername": consumername,
                "streams": streams,
                "count": count,
                "block": block,
            }
        )
        return self.read_response

    async def xack(self, stream: str, group: str, *ids: str) -> int:
        self.acked.append((stream, group, ids[0]))
        return 1

    async def aclose(self) -> None:
        self.closed = True


def _build(
    redis: _FakeRedis,
) -> RedisStreamConsumer:
    return RedisStreamConsumer(
        redis_url="redis://unused",
        stream="books:ingest",
        group="ingest-workers",
        consumer_name="worker-1",
        redis_client=redis,
    )


async def test_start_pings_and_creates_group_from_zero():
    redis = _FakeRedis()
    consumer = _build(redis)

    await consumer.start()

    assert redis.pinged == 1
    # 从 "0" 开始，worker 启动前积压的消息也能被消费
    assert redis.groups == [
        {
            "stream": "books:ingest",
            "group": "ingest-workers",
            "id": "0",
            "mkstream": True,
        }
    ]


async def test_start_ignores_busygroup():
    """多个 worker 同时启动时，组已存在是正常情况。"""
    redis = _FakeRedis()
    redis.group_error = ResponseError(
        "BUSYGROUP Consumer Group name already exists"
    )
    consumer = _build(redis)

    await consumer.start()  # 不应抛出


async def test_start_reraises_other_redis_errors():
    redis = _FakeRedis()
    redis.group_error = ResponseError("ERR no such key")
    consumer = _build(redis)

    with pytest.raises(ResponseError, match="no such key"):
        await consumer.start()


async def test_read_new_returns_stream_messages():
    redis = _FakeRedis()
    redis.read_response = [
        [
            "books:ingest",
            [
                ("1-0", {"job_id": "job_1", "book_id": "book_1"}),
                ("2-0", {"job_id": "job_2", "book_id": "book_2"}),
            ],
        ]
    ]
    consumer = _build(redis)

    messages = await consumer.read_new(count=2, block_ms=100)

    assert messages == [
        StreamMessage(id="1-0", fields={"job_id": "job_1", "book_id": "book_1"}),
        StreamMessage(id="2-0", fields={"job_id": "job_2", "book_id": "book_2"}),
    ]
    assert redis.reads == [
        {
            "groupname": "ingest-workers",
            "consumername": "worker-1",
            "streams": {"books:ingest": ">"},
            "count": 2,
            "block": 100,
        }
    ]


async def test_read_new_returns_empty_on_block_timeout():
    redis = _FakeRedis()
    redis.read_response = None
    consumer = _build(redis)

    assert await consumer.read_new(count=1, block_ms=10) == []


async def test_ack_passes_stream_group_and_message_id():
    redis = _FakeRedis()
    consumer = _build(redis)

    await consumer.ack("1-0")

    assert redis.acked == [("books:ingest", "ingest-workers", "1-0")]


async def test_aclose_closes_redis():
    redis = _FakeRedis()
    consumer = _build(redis)

    await consumer.aclose()

    assert redis.closed is True


async def test_constructor_requires_group():
    with pytest.raises(ValueError, match="QUEUE_GROUP"):
        RedisStreamConsumer(
            redis_url="redis://unused",
            stream="books:ingest",
            group="",
            consumer_name="worker-1",
        )
