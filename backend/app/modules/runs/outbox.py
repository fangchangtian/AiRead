import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.modules.runs.repository import AgentRunOutbox

logger = get_logger(__name__)


class RunPublishError(Exception):
    """The transport did not confirm publication of a Run dispatch."""


class RunOutboxDispatcher:
    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], publish: Callable[[UUID, UUID], Awaitable[str]],
    ) -> None:
        self._sessions = sessions
        self._publish = publish

    async def dispatch_one(self) -> bool:
        # Keep one locked row per transaction. The bounded publish can be repeated after a crash.
        async with self._sessions.begin() as db:
            dispatch = await db.scalar(select(AgentRunOutbox).where(
                AgentRunOutbox.published_at.is_(None), AgentRunOutbox.available_at <= func.now(),
            ).order_by(AgentRunOutbox.available_at, AgentRunOutbox.id).limit(1).with_for_update(skip_locked=True))
            if dispatch is None:
                return False
            dispatch.publish_attempts += 1
            try:
                async with asyncio.timeout(3):
                    message_id = await self._publish(dispatch.id, dispatch.run_id)
            except (RunPublishError, TimeoutError) as error:
                now = await db.scalar(select(func.clock_timestamp()))
                dispatch.available_at = now + timedelta(seconds=2 ** min(dispatch.publish_attempts - 1, 5))
                logger.warning("run_dispatch_publish_failed", run_id=str(dispatch.run_id), dispatch_id=str(dispatch.id),
                               publish_attempts=dispatch.publish_attempts, error_type=type(error).__name__)
            else:
                dispatch.published_at = await db.scalar(select(func.clock_timestamp()))
                logger.info("run_dispatch_published", run_id=str(dispatch.run_id), dispatch_id=str(dispatch.id),
                            message_id=message_id)
            return True
