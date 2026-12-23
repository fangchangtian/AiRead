"""Bounded local tasks. A worker never owns or renews a Run grant itself."""

import asyncio

from structlog import get_logger

from ai_read_harness.run.exceptions import RunOwnershipLost, RunResultUnavailable
from ai_read_harness.run.service import RunService

logger = get_logger(__name__)


class LocalWorker:
    def __init__(self, service: RunService, capacity: int):
        self._service = service
        self._capacity = capacity
        self._tasks: dict[str, asyncio.Task[None]] = {}

    @property
    def available(self) -> int:
        return self._capacity - len(self._tasks)

    def dispatch(self, run_id: str) -> None:
        if run_id in self._tasks or not self.available:
            return
        task = asyncio.create_task(self._execute(run_id))
        self._tasks[run_id] = task
        task.add_done_callback(lambda _: self._tasks.pop(run_id, None))

    async def _execute(self, run_id: str) -> None:
        try:
            await self._service.dispatch_scheduled(run_id)
        except (RunOwnershipLost, RunResultUnavailable):
            # A concurrent owner or a terminal transition can win after discovery.
            return
        except Exception as error:
            logger.warning(
                "scheduled_dispatch_failed",
                run_id=run_id,
                error_type=type(error).__name__,
            )

    async def drain(self, grace: float) -> None:
        tasks = tuple(self._tasks.values())
        if not tasks:
            return
        _, pending = await asyncio.wait(tasks, timeout=grace)
        for task in pending:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
