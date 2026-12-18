from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.modules.runs.outbox import RunPublishError


class RunStreamPublisher:
    def __init__(self, redis_url: str, stream: str) -> None:
        self._stream = stream
        self._redis = Redis.from_url(redis_url, protocol=2, decode_responses=True)

    async def publish(self, dispatch_id: UUID, run_id: UUID) -> str:
        try:
            message_id = await self._redis.xadd(
                self._stream, {"dispatch_id": str(dispatch_id), "run_id": str(run_id)},
                maxlen=10_000, approximate=True,
            )
        except RedisError as error:
            raise RunPublishError("Redis did not confirm the Run dispatch") from error
        if not message_id:
            raise RunPublishError("Redis returned no Run message ID")
        return message_id

    async def aclose(self) -> None:
        await self._redis.aclose()
