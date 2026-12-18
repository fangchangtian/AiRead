"""Shared atomic boundary. Only the trusted host should retain the store."""

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from ai_read_harness.contracts import Identifier
from ai_read_harness.run.exceptions import (
    RunNotFound,
    RunRepositoryUnavailable,
)
from ai_read_harness.run.models import RunRecord

from .._runs import _StoredRun
from .clock import MemoryClock, SystemMemoryClock

if TYPE_CHECKING:
    from ai_read_harness.checkpoints import CheckpointKey
    from ai_read_harness.tools.repository import ToolVerifier

    from .checkpoints import CheckpointSeries
    from .runs import InMemoryRunRepository
    from .tools import _StoredRunTools


class MemoryStore:
    def __init__(
        self,
        *,
        clock: MemoryClock | None = None,
        tool_verifier: "ToolVerifier | None" = None,
    ) -> None:
        self._clock = clock if clock is not None else SystemMemoryClock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = asyncio.Lock()
        self._changes: dict[Identifier, tuple[int, asyncio.Condition]] = {}
        self._runs: dict[Identifier, _StoredRun] = {}
        self._tools: dict[Identifier, _StoredRunTools] = {}
        self._checkpoints: dict[CheckpointKey, CheckpointSeries] = {}
        self._materials: dict[tuple[str, int | None, str], str] = {}
        self._workflow_inputs: dict[Identifier, str] = {}
        self._agent_entries: dict[Identifier, str | None] = {}
        self._agent_snapshots: dict[Identifier, str] = {}
        self._tool_verifier = tool_verifier
        self._last_now: datetime | None = None
        self._manager: InMemoryRunRepository | None = None

    def management_repository(self) -> "InMemoryRunRepository":
        """Explicit host-only handle. Ordinary repository handles cannot finalize unowned Runs."""
        from .runs import InMemoryRunRepository

        if self._manager is None:
            self._manager = InMemoryRunRepository(self)
        return self._manager

    def _boundary(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        elif self._loop is not loop:
            raise RuntimeError("MemoryStore belongs to another event loop")
        return self._lock

    def _now(self) -> datetime:
        try:
            value = self._clock.now()
            if value.utcoffset() is None:
                raise ValueError("Naive clock")
            value = value.astimezone(UTC)
            if self._last_now is not None and value < self._last_now:
                raise ValueError("Clock moved backwards")
        except Exception as exc:
            raise RunRepositoryUnavailable("Invalid authority clock") from exc
        self._last_now = value
        return value

    def _read(self, run_id: Identifier) -> _StoredRun:
        try:
            return self._runs[run_id]
        except KeyError:
            raise RunNotFound(run_id) from None

    def _commit(self, state: _StoredRun) -> RunRecord:
        key = state.record.run_id
        if key not in self._changes:
            self._changes[key] = (0, asyncio.Condition(self._lock))
        if self._runs.get(key) is not state:
            version, condition = self._changes[key]
            self._changes[key] = (version + 1, condition)
            condition.notify_all()
        self._runs[key] = state
        return state.record

    async def _wait_for_change(self, run_id: Identifier, after: int) -> int:
        async with self._boundary():
            self._read(run_id)
            _, condition = self._changes[run_id]
            await condition.wait_for(lambda: self._changes[run_id][0] > after)
            return self._changes[run_id][0]
