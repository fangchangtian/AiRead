"""WorkerLoop 测试：用假 consumer + 假 handler 验证 ack 规则。"""

from __future__ import annotations

import asyncio

import pytest

from app.infra.queue.stream_consumer import StreamMessage
from app.worker.loop import WorkerLoop

pytestmark = pytest.mark.asyncio


class _FakeConsumer:
    def __init__(self, batches: list[list[StreamMessage]] | None = None) -> None:
        self.batches = list(batches or [])
        self.reads: list[dict] = []
        self.acked: list[str] = []

    async def read_new(self, *, count: int, block_ms: int) -> list[StreamMessage]:
        self.reads.append({"count": count, "block_ms": block_ms})
        if not self.batches:
            return []
        return self.batches.pop(0)

    async def ack(self, message_id: str) -> None:
        self.acked.append(message_id)


class _FakeHandler:
    def __init__(self, *, fail_job_ids: set[str] | None = None) -> None:
        self.seen: list[StreamMessage] = []
        self._fail_job_ids = fail_job_ids or set()

    async def __call__(self, message: StreamMessage) -> None:
        self.seen.append(message)
        if message.fields.get("job_id") in self._fail_job_ids:
            raise RuntimeError("handler boom")


def _message(message_id: str, job_id: str | None = "job_1") -> StreamMessage:
    fields = {"book_id": "book_1"}
    if job_id is not None:
        fields["job_id"] = job_id
    return StreamMessage(id=message_id, fields=fields)


async def test_run_once_acks_after_successful_handler():
    consumer = _FakeConsumer(
        [[_message("1-0", "job_1"), _message("2-0", "job_2")]]
    )
    handler = _FakeHandler()
    loop = WorkerLoop(consumer, handler, block_ms=123, batch_size=2)

    processed = await loop.run_once()

    assert processed == 2
    assert consumer.acked == ["1-0", "2-0"]
    assert [m.fields["job_id"] for m in handler.seen] == ["job_1", "job_2"]
    # 读取参数要按 worker 配置传下去
    assert consumer.reads == [{"count": 2, "block_ms": 123}]


async def test_run_once_acks_malformed_message_without_calling_handler():
    """没有 job_id 的毒消息要 ack 掉，不能堵住队列。"""
    consumer = _FakeConsumer(
        [[_message("1-0", None), _message("2-0", "job_2")]]
    )
    handler = _FakeHandler()
    loop = WorkerLoop(consumer, handler)

    processed = await loop.run_once()

    assert processed == 1
    assert consumer.acked == ["1-0", "2-0"]
    assert [m.id for m in handler.seen] == ["2-0"]


async def test_handler_failure_leaves_message_pending():
    consumer = _FakeConsumer([[_message("1-0", "job_bad")]])
    handler = _FakeHandler(fail_job_ids={"job_bad"})
    loop = WorkerLoop(consumer, handler)

    processed = await loop.run_once()

    # 失败不 ack：消息留在 pending，等后续重投
    assert processed == 0
    assert consumer.acked == []


async def test_loop_continues_after_a_failed_message():
    consumer = _FakeConsumer(
        [
            [_message("1-0", "job_bad")],
            [_message("2-0", "job_ok")],
        ]
    )
    handler = _FakeHandler(fail_job_ids={"job_bad"})
    loop = WorkerLoop(consumer, handler)

    assert await loop.run_once() == 0
    assert await loop.run_once() == 1
    assert consumer.acked == ["2-0"]


async def test_run_forever_stops_after_stop_call():
    consumer = _FakeConsumer()
    loop = WorkerLoop(consumer, _FakeHandler())

    async def read_then_stop(*, count: int, block_ms: int) -> list:
        loop.stop()
        return []

    consumer.read_new = read_then_stop  # type: ignore[method-assign]

    await asyncio.wait_for(loop.run_forever(), timeout=1)


async def test_constructor_rejects_bad_batch_size():
    with pytest.raises(ValueError, match="batch_size"):
        WorkerLoop(_FakeConsumer(), _FakeHandler(), batch_size=0)
