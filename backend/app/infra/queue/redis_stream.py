"""Redis Stream 版任务队列。

为什么用 Stream 而不是 List：
- List（LPUSH + BRPOP）取走就没了，worker 崩溃任务直接丢；
- Stream 有消费组、XACK、pending 列表，worker 可以“至少一次”消费、
  失败后重投，后续要做重试也方便。

投递侧只负责 `XADD`，消费组由 worker 负责创建
（`XGROUP CREATE books:ingest ingest-workers 0 MKSTREAM`），
职责分开：队列只管“放进去”，worker 管“怎么取、怎么确认”。

契约（和 `IngestQueue` 端口一致）：
- `enqueue` 失败必须抛异常。service 的 `_enqueue_or_fail` 依赖这个异常，
  把 job / book 标成 failed 并返回 503 `INGEST_ENQUEUE_FAILED`；
- 绝不能 `except: pass`，否则前端会一直轮询一个永远不会动的任务。
"""

from __future__ import annotations

from typing import Any

from redis.asyncio import Redis
from structlog import get_logger
from structlog.contextvars import get_contextvars

from app.infra.observability import trace_id

logger = get_logger(__name__)


class RedisStreamIngestQueue:
    """用一条 Redis Stream 承载所有书籍解析任务。"""

    def __init__(
        self,
        *,
        redis_url: str,
        stream: str,
        maxlen: int = 10000,
        redis_client: Any = None,
    ) -> None:
        """参数：

        redis_url：如 `redis://127.0.0.1:6379/0`；
        stream：stream 名，默认 `books:ingest`；
        maxlen：近似裁剪长度，防止 stream 无限增长；
        redis_client：测试时可注入假客户端，不传就按 URL 建连接。
        """
        if not stream:
            raise ValueError("QUEUE_STREAM 不能为空")

        self._stream = stream
        self._maxlen = maxlen
        self._redis = redis_client or Redis.from_url(
            redis_url,
            decode_responses=True,
            protocol=2,
        )

    async def start(self) -> None:
        """启动时 ping 一次，Redis 不可用就 fail-fast。

        比起“第一个上传请求才 503”，启动时直接报错更容易定位配置问题。
        """
        await self._redis.ping()

    async def aclose(self) -> None:
        """关闭连接。"""
        await self._redis.aclose()

    async def enqueue(
        self,
        *,
        job_id: str,
        book_id: str,
        job_type: str,
        mode: str,
    ) -> None:
        """把一条任务投进 stream。

        消息体只放“worker 找回任务所需的最小信息”：job_id 是主键，
        其余字段方便 worker 打日志 / 分流，不必再查库就能知道任务类型。
        """
        context = get_contextvars()
        correlation = {"trace_id": context.get("trace_id") or trace_id()}
        if request_id := context.get("request_id"):
            correlation["request_id"] = request_id
        message_id = await self._redis.xadd(
            self._stream,
            {
                "job_id": job_id,
                "book_id": book_id,
                "job_type": job_type,
                "mode": mode,
                **correlation,
            },
            maxlen=self._maxlen,
            approximate=True,
        )

        if not message_id:
            # 正常 XADD 一定返回消息 ID；返回空说明客户端/服务端行为异常。
            raise RuntimeError("Redis XADD 未返回消息 ID")

        logger.info(
            "ingest_job_enqueued",
            stream=self._stream,
            message_id=message_id,
            **correlation,
            job_id=job_id,
            book_id=book_id,
            job_type=job_type,
            mode=mode,
        )
