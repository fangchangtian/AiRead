"""State for one attempt. No control state is shared by concurrent executes."""

import asyncio
from datetime import datetime
from enum import Enum, auto
from uuid import UUID

from ai_read_harness.exceptions import ExecutionTimeoutError, RunControlError
from ai_read_harness.run.context import RunContext
from ai_read_harness.run.exceptions import (
    RunCancellationRequested,
    RunOwnershipLost,
    RunRepositoryUnavailable,
)
from ai_read_harness.run.operations import OwnershipCheck
from ai_read_harness.run.ownership import ClaimedAttempt
from ai_read_harness.run.repository import RunRepository

from .cancellation import WaitExpired, bounded, remaining
from .config import RuntimeConfig


class _OwnershipState(Enum):
    ACTIVE = auto()
    UNCERTAIN = auto()
    LOST = auto()


class _ExecutionPhase(Enum):
    PREPARING = auto()
    EXECUTING = auto()
    STOPPING = auto()
    CLOSED = auto()


class AttemptControl:
    def __init__(
        self, repository: RunRepository, attempt: ClaimedAttempt, config: RuntimeConfig
    ):
        self.repository = repository
        self.owner = attempt.ownership
        self.lease_seconds = attempt.lease_seconds
        self.config = config
        self.state = _OwnershipState.UNCERTAIN
        self.phase = _ExecutionPhase.PREPARING
        self.loop = asyncio.get_running_loop()
        self._lock = asyncio.Lock()
        self.context: RunContext | None = None
        self.lease_end: float | None = None
        self.renew_at: float | None = None
        self.unverified_tools: set[UUID] = set()
        self.stop: RunControlError | RunRepositoryUnavailable | None = None
        self.stopped: asyncio.Future[None] = self.loop.create_future()

    def signal(self, error: RunControlError | RunRepositoryUnavailable) -> None:
        if self.stop is None or isinstance(error, RunOwnershipLost):
            self.stop = error
        if not self.stopped.done():
            self.stopped.set_result(None)

    def _business_allowed(self) -> None:
        if self.stop is not None:
            raise self.stop
        if self.phase in (_ExecutionPhase.STOPPING, _ExecutionPhase.CLOSED):
            raise RunControlError("Attempt no longer accepts work")
        if self.context and self.context.is_expired(now=self.loop.time()):
            self.signal(ExecutionTimeoutError())
            raise ExecutionTimeoutError()

    def check_local_active(self) -> None:
        """Fast local gate for provisional output. Never authorizes a storage write."""
        self._business_allowed()
        if self.phase is not _ExecutionPhase.EXECUTING:
            raise RunControlError("Attempt is not executing")
        if self.state is _OwnershipState.LOST:
            raise RunOwnershipLost()
        if self.state is not _OwnershipState.ACTIVE or (
            self.lease_end is not None and self.loop.time() >= self.lease_end
        ):
            raise RunRepositoryUnavailable("Execution authority needs confirmation")

    async def ensure_active(self) -> None:
        self._business_allowed()
        await self.refresh()
        self._business_allowed()

    def _sample(self, check: OwnershipCheck, before: float) -> None:
        def local(utc: datetime) -> float:
            return before + (utc - check.authority_now).total_seconds()

        run = check.run
        self.owner = check.ownership
        until = self.owner.lease_until
        if until is not None and self.lease_seconds is not None:
            self.lease_end = local(until)
            self.renew_at = self.lease_end - 2 * self.lease_seconds / 3
        if self.context is None:
            deadline = local(run.deadline_at) if run.deadline_at else None
            self.context = RunContext(
                run_id=run.run_id, attempt=self.owner.attempt, deadline=deadline
            )
        self.state = _OwnershipState.ACTIVE
        if run.cancel_requested_at is not None and (
            run.deadline_at is None or run.cancel_requested_at < run.deadline_at
        ):
            self.signal(RunCancellationRequested())
        elif run.deadline_at is not None and check.authority_now >= run.deadline_at:
            self.signal(ExecutionTimeoutError())

    async def refresh(self) -> None:
        """Serialize renewal and checks. Never let an older sample undo a loss."""
        async with self._lock:
            if self.state is _OwnershipState.LOST:
                raise RunOwnershipLost()
            if self.stop is not None:
                raise self.stop
            limit = self.loop.time() + self.config.ownership_uncertainty_timeout_seconds
            if self.lease_end is not None:
                limit = min(limit, self.lease_end)
            if (
                self.context
                and self.context.deadline is not None
                and self.phase is _ExecutionPhase.EXECUTING
            ):
                limit = min(limit, self.context.deadline)
            while self.phase not in (_ExecutionPhase.CLOSED, _ExecutionPhase.STOPPING):
                try:
                    before = self.loop.time()
                    check = await bounded(
                        self.repository.check_ownership(self.owner), limit
                    )
                    if self.phase in (_ExecutionPhase.STOPPING, _ExecutionPhase.CLOSED):
                        return
                    self._sample(check, before)
                    if self.stop is not None:
                        return
                    if self.renew_at is not None and self.loop.time() >= self.renew_at:
                        assert (
                            self.lease_seconds is not None
                            and self.lease_end is not None
                        )
                        before = self.loop.time()
                        self.owner = await bounded(
                            self.repository.renew(
                                self.owner, lease_seconds=self.lease_seconds
                            ),
                            min(limit, self.lease_end),
                        )
                        self.lease_end = before + self.lease_seconds
                        self.renew_at = before + self.lease_seconds / 3
                    return
                except RunOwnershipLost as error:
                    self.state = _OwnershipState.LOST
                    self.signal(error)
                    raise
                except (RunRepositoryUnavailable, WaitExpired) as error:
                    self.state = _OwnershipState.UNCERTAIN
                    if not remaining(limit):
                        if self.context and self.context.is_expired(
                            now=self.loop.time()
                        ):
                            self.signal(ExecutionTimeoutError())
                            raise ExecutionTimeoutError() from error
                        unavailable = RunRepositoryUnavailable(
                            "Cannot confirm execution authority"
                        )
                        self.signal(unavailable)
                        raise unavailable from error
                    await asyncio.sleep(min(0.05, remaining(limit)))
