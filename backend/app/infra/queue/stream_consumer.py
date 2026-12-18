"""Redis Stream 消费端：建消费组、读新消息、ack、关闭连接。

和生产者（`app/infra/queue/redis_stream.py`）分开：
- 生产者只负责 XADD，不关心谁消费；
- 消费端负责 XGROUP CREATE、XREADGROUP、XACK。

为什么组起始 ID 用 "0" 而不是 "$"？
用 "$" 只消费“建组之后”的新消息；如果 worker 晚于上传启动，
早就在 stream 里的任务会被直接跳过。用 "0" 能把建组前的积压也读出来。

为什么显式用 RESP2（`protocol=2`）？
本机 Redis 是 5.0（Windows 版），不支持 RESP3 的 HELLO 握手，
redis-py 默认走 RESP3 会直接报 `unknown command 'HELLO'`。
RESP2 在新版本 Redis 上同样可用，所以统一用它换取兼容性。

通过 XPENDING + XCLAIM 回收超时消息，兼容 Redis 5。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import ResponseError
from structlog import get_logger

logger = get_logger(__name__)
_REDIS_RESPONSE_TIMEOUT = 5.0


class MessageDeferred(Exception):
    """处理器请求暂缓确认，等待后续重新认领消息。"""


@dataclass(frozen=True, slots=True)
class StreamMessage:
    """一条 stream 消息：消息 ID + 全部字段。"""

    id: str
    fields: dict[str, str]
    deliveries: int = 1


class RedisStreamConsumer:
    """Redis Stream 的消费端实现。

    职责边界：
    - 建组（幂等）、读新消息、ack、关闭连接；
    - 不解析消息内容、不决定任务成败，这些是 worker 的事。
    """

    def __init__(
        self,
        *,
        redis_url: str,
        stream: str,
        group: str,
        consumer_name: str,
        redis_client: Any = None,
    ) -> None:
        """参数：

        redis_url：如 `redis://127.0.0.1:6379/0`；
        stream：stream 名，必须和生产者一致；
        group：消费组名，必须和生产者配置的 `QUEUE_GROUP` 一致；
        consumer_name：组内消费者名，多进程部署时要互不相同；
        redis_client：测试时可注入假客户端，不传就按 URL 建连接。
        """
        if not redis_url:
            raise ValueError("QUEUE_REDIS_URL 不能为空")
        if not stream:
            raise ValueError("QUEUE_STREAM 不能为空")
        if not group:
            raise ValueError("QUEUE_GROUP 不能为空")
        if not consumer_name:
            raise ValueError("WORKER_CONSUMER_NAME 不能为空")

        self._stream = stream
        self._group = group
        self._consumer_name = consumer_name
        self._pending_start = "-"
        self._redis = redis_client or Redis.from_url(
            redis_url,
            decode_responses=True,
            protocol=2,
            socket_timeout=None,
        )

    async def start(self) -> None:
        """启动时 ping 一次，并确保消费组存在。

        组已存在（多个 worker 同时启动）时 Redis 返回 BUSYGROUP，
        这是正常情况，吞掉即可；其它错误必须抛出，不能假装启动成功。
        """
        async with asyncio.timeout(_REDIS_RESPONSE_TIMEOUT):
            await self._redis.ping()

        try:
            async with asyncio.timeout(_REDIS_RESPONSE_TIMEOUT):
                await self._redis.xgroup_create(
                    self._stream,
                    self._group,
                    id="0",
                    mkstream=True,
                )
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

        logger.info(
            "stream_consumer_ready",
            stream=self._stream,
            group=self._group,
            consumer_name=self._consumer_name,
        )

    async def read_new(
        self,
        *,
        count: int = 1,
        block_ms: int | None = 5000,
    ) -> list[StreamMessage]:
        """读取尚未投递给任何消费者的新消息（`>`）。

        返回空列表表示这一轮没有任务（阻塞超时），不是错误。
        """
        # Give Redis time to finish BLOCK and return its empty response.
        # BLOCK 0 explicitly requests an indefinite wait.
        timeout = None if block_ms == 0 else (block_ms or 0) / 1000 + _REDIS_RESPONSE_TIMEOUT
        async with asyncio.timeout(timeout):
            response = await self._redis.xreadgroup(
                groupname=self._group,
                consumername=self._consumer_name,
                streams={self._stream: ">"},
                count=count,
                block=block_ms,
            )
        if not response:
            return []

        messages: list[StreamMessage] = []
        for _stream_name, entries in response:
            for message_id, fields in entries:
                messages.append(
                    StreamMessage(id=message_id, fields=dict(fields))
                )
        return messages

    async def claim_idle(self, *, count: int, idle_ms: int) -> list[StreamMessage]:
        # Redis 5 has neither XAUTOCLAIM nor XPENDING's IDLE/exclusive range options.
        page_size = max(100, count)
        async with asyncio.timeout(_REDIS_RESPONSE_TIMEOUT):
            pending = await self._redis.xpending_range(
                self._stream, self._group, self._pending_start, "+", page_size
            )
            idle_ms = max(1, idle_ms)
            eligible = {}
            scanned = 0
            for entry in pending:
                scanned += 1
                if entry["time_since_delivered"] >= idle_ms:
                    eligible[entry["message_id"]] = entry["times_delivered"] + 1
                    if len(eligible) == count:
                        break
            if scanned == len(pending) and len(pending) < page_size:
                self._pending_start = "-"
            else:
                timestamp, sequence = pending[scanned - 1]["message_id"].split("-")
                self._pending_start = f"{timestamp}-{int(sequence) + 1}"
            if not eligible:
                return []
            claimed = await self._redis.xclaim(
                self._stream, self._group, self._consumer_name, idle_ms, list(eligible)
            )
        return [StreamMessage(message_id, dict(fields), eligible[message_id])
                for message_id, fields in claimed]

    async def ack(self, message_id: str) -> None:
        """确认消息已处理，从 pending 列表移除。

        handler 正常返回后调用。临时失败的消息留在 pending 中等待回收。
        """
        async with asyncio.timeout(_REDIS_RESPONSE_TIMEOUT):
            await self._redis.xack(self._stream, self._group, message_id)

    async def aclose(self) -> None:
        """关闭连接。"""
        await self._redis.aclose()
