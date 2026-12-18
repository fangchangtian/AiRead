"""消费新消息与超时 pending 消息，处理完成后 ack。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from time import perf_counter

from structlog import get_logger
from structlog.contextvars import bound_contextvars

from app.infra.observability import trace_id
from app.infra.queue.stream_consumer import (
    MessageDeferred,
    RedisStreamConsumer,
    StreamMessage,
)

logger = get_logger(__name__)

# handler 的形态：吃一条消息，成功返回 None，失败抛异常。
MessageHandler = Callable[[StreamMessage], Awaitable[None]]

# 读 Redis 出错后的初始退避时间；之后翻倍，封顶 max_backoff_seconds。
_INITIAL_BACKOFF_SECONDS = 0.5


class WorkerLoop:
    """消费循环：把“读、处理、ack”串起来。"""

    def __init__(
        self,
        consumer: RedisStreamConsumer,
        handler: MessageHandler,
        *,
        block_ms: int = 5000,
        batch_size: int = 1,
        max_backoff_seconds: float = 5.0,
        claim_idle_ms: int | None = None,
    ) -> None:
        """参数：

        consumer：Redis Stream 消费端；
        handler：每条消息的处理函数；
        block_ms：XREADGROUP 的阻塞时间，没有消息时最多等这么久；
        batch_size：一次读几条，最小闭环用 1；
        max_backoff_seconds：Redis 故障时的最大退避时间。
        """
        if batch_size < 1:
            raise ValueError("batch_size 必须 >= 1")
        if block_ms < 0:
            raise ValueError("block_ms 不能为负数")

        self._consumer = consumer
        self._handler = handler
        self._block_ms = block_ms
        self._batch_size = batch_size
        self._max_backoff = max_backoff_seconds
        self._claim_idle_ms = claim_idle_ms
        self._stopped = False

    def stop(self) -> None:
        """请求停止：正在处理的消息会先处理完，再退出循环。"""
        self._stopped = True

    async def run_once(self) -> int:
        """读一批、逐条处理并 ack；返回成功处理（已 ack）的条数。

        单独抽出来是为了测试：不用起进程、不用等阻塞超时。
        """
        messages = []
        if self._claim_idle_ms is not None:
            messages = await self._consumer.claim_idle(count=self._batch_size, idle_ms=self._claim_idle_ms)
        block_ms = self._block_ms
        if self._claim_idle_ms is not None:
            # Poll periodically even when no new messages arrive.
            block_ms = None if messages else min(block_ms or 5000, max(100, self._claim_idle_ms))
        messages.extend(await self._consumer.read_new(count=self._batch_size, block_ms=block_ms))

        processed = 0
        for message in messages:
            # 没有 job_id 说明消息不是本系统写的（或格式已损坏）。
            # 这种消息 handler 处理不了，ack 掉，否则会永远堵在最前面。
            if not message.fields.get("job_id"):
                logger.warning(
                    "worker_skip_malformed_message",
                    message_id=message.id,
                )
                await self._consumer.ack(message.id)
                continue

            correlation = {"trace_id": message.fields.get("trace_id") or trace_id()}
            if request_id := message.fields.get("request_id"):
                correlation["request_id"] = request_id
            with bound_contextvars(
                **correlation, job_id=message.fields["job_id"], message_id=message.id,
                deliveries=message.deliveries,
            ):
                started = perf_counter()
                try:
                    await self._handler(message)
                except MessageDeferred:
                    logger.info("worker_message_deferred", outcome="deferred")
                    continue
                except Exception as error:
                    logger.warning("worker_message_failed", outcome="pending", error_type=type(error).__name__)
                    continue
                try:
                    await self._consumer.ack(message.id)
                except Exception as error:
                    logger.warning("worker_ack_failed", outcome="failed", error_type=type(error).__name__)
                    raise
                logger.info("worker_message_acked", outcome="acked",
                            elapsed_ms=round((perf_counter() - started) * 1000, 1))
                processed += 1

        return processed

    async def run_forever(self) -> None:
        """一直消费，直到调用 stop() 或进程被中断。"""
        backoff = _INITIAL_BACKOFF_SECONDS
        self._stopped = False

        while not self._stopped:
            try:
                await self.run_once()
                backoff = _INITIAL_BACKOFF_SECONDS
            except asyncio.CancelledError:
                raise
            except Exception:
                # Redis 暂时不可用：退避后重试，别让 worker 直接退出。
                logger.exception(
                    "worker_loop_error",
                    backoff_seconds=backoff,
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, self._max_backoff)

        logger.info("worker_loop_stopped")
