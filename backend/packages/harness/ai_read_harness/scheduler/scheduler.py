"""Discovery is a hint. Only RunService acquisition authorizes execution."""

import asyncio

from structlog import get_logger

from ai_read_harness.run.service import RunService

from .config import SchedulerConfig
from .worker import LocalWorker

logger = get_logger(__name__)


class InProcessScheduler:
    def __init__(self, *, service: RunService, config: SchedulerConfig | None = None):
        self._config = config or SchedulerConfig()
        self._service = service
        self._worker = LocalWorker(service, self._config.max_concurrency)
        self._stop = asyncio.Event()
        self._poller: asyncio.Task[None] | None = None
        self._closing: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._closing is not None:
            raise RuntimeError("Create a new scheduler after shutdown")
        if self._poller is None:
            self._service.require_scheduling()
            self._poller = asyncio.create_task(self._poll())

    async def _poll(self) -> None:
        cursor = None
        while not self._stop.is_set():
            capacity = self._worker.available
            if capacity:
                try:
                    ids = await self._service.scheduled_ids(
                        after=cursor, limit=capacity
                    )
                    # Keep scanning past unavailable versions and broken factories.
                    cursor = ids[-1] if len(ids) == capacity else None
                    for run_id in ids:
                        if self._stop.is_set():
                            return
                        self._worker.dispatch(run_id)
                except Exception as error:
                    logger.warning(
                        "scheduler_scan_failed", error_type=type(error).__name__
                    )
            try:
                await asyncio.wait_for(
                    self._stop.wait(), self._config.poll_interval_seconds
                )
            except TimeoutError:
                pass

    async def stop(self) -> None:
        if self._poller is None:
            return
        if self._closing is None:
            self._stop.set()
            self._closing = asyncio.create_task(self._shutdown(self._poller))
        await asyncio.shield(self._closing)

    async def _shutdown(self, poller: asyncio.Task[None]) -> None:
        poller.cancel()
        await asyncio.gather(poller, return_exceptions=True)
        await self._worker.drain(self._config.shutdown_grace_seconds)
