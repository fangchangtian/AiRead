import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import timedelta
from typing import Generic, TypeVar

from structlog import get_logger

from ai_read_harness.run.exceptions import RunOwnershipLost
from ai_read_harness.run.ownership import ClaimedAttempt
from ai_read_harness.run.repository import RunClaimRepository

logger = get_logger(__name__)
RunT = TypeVar("RunT", bound=ClaimedAttempt)


class RunScheduler(Generic[RunT]):
    """Poll and dispatch one claimed attempt at a time."""

    def __init__(
        self,
        repository: RunClaimRepository[RunT],
        execute_attempt: Callable[[RunT], Awaitable[None]],
        *,
        workflow: str,
        config_version: str,
        lease: timedelta,
        poll_seconds: float,
        storage_errors: tuple[type[Exception], ...],
    ) -> None:
        self._repository = repository
        self._execute_attempt = execute_attempt
        self._workflow = workflow
        self._config_version = config_version
        self._lease = lease
        self._poll = poll_seconds
        self._storage_errors = storage_errors

    async def run_one(self) -> bool:
        run = await self._repository.claim(self._workflow, self._config_version, self._lease)
        if run is None:
            return False
        await self._run_claimed(run)
        return True

    async def _run_claimed(self, run: RunT) -> None:
        try:
            await self._execute_attempt(run)
        except RunOwnershipLost:
            logger.info("run_ownership_lost", run_id=run.ownership.run_id, attempt=run.ownership.attempt)

    async def serve(self, stop: asyncio.Event | None = None) -> None:
        while stop is None or not stop.is_set():
            try:
                if await self.run_one():
                    continue
            except self._storage_errors as error:
                logger.warning("run_worker_storage_unavailable", error_type=type(error).__name__)
            if stop is None:
                await asyncio.sleep(self._poll)
            else:
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=self._poll)


async def stop_run_worker(task: asyncio.Task[None], *, grace_seconds: float = 0) -> None:
    if grace_seconds > 0:
        done, _ = await asyncio.wait((task,), timeout=grace_seconds)
        if done:
            await task
            return
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
