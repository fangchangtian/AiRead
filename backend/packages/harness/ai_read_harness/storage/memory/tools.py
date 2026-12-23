"""Run-scoped tool records sharing the Run authority's lock and clock."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Self

from ai_read_harness.contracts import Identifier
from ai_read_harness.run.ownership import RunOwnership
from ai_read_harness.tools.exceptions import ToolExecutionConflict
from ai_read_harness.tools.execution import (
    ToolExecution,
    ToolExecutionAttempt,
)
from ai_read_harness.tools.execution import (
    ToolExecutionStatus as Status,
)
from ai_read_harness.tools.repository import ToolVerifier

from .._runs import authorize
from .._tools import (
    TerminalToolOperations,
    ToolChange,
    ToolOperations,
    require_terminal,
    validate_limit,
)
from .runs import InMemoryRunRepository
from .state import MemoryStore


@dataclass(frozen=True, slots=True)
class _StoredToolExecution:
    current: ToolExecution
    attempts: tuple[ToolExecutionAttempt, ...] = ()


@dataclass(slots=True)
class _StoredRunTools:
    limit: int
    changed: asyncio.Condition
    version: int = 0
    calls: dict[Identifier, _StoredToolExecution] = field(default_factory=dict)

    def publish(self, updated: ToolExecution) -> None:
        # Construct a detached, fully validated snapshot before the single mutation.
        current = ToolExecution.model_validate(updated.model_dump())
        key = current.record.call_id
        previous = self.calls.get(key)
        history = previous.attempts if previous else ()
        latest = current.latest
        if latest is not None:
            if history and history[-1].attempt_id == latest.attempt_id:
                history = history[:-1]
            if latest.attempt_no != len(history) + 1:
                raise ToolExecutionConflict("Out-of-order tool attempt")
            history = (*history, latest)
        self.calls[key] = _StoredToolExecution(current, history)
        self.version += 1
        self.changed.notify_all()


@dataclass(frozen=True, slots=True, repr=False)
class InMemoryToolExecutionRepository(ToolOperations):
    _store: MemoryStore
    _owner: RunOwnership

    @classmethod
    async def bind(
        cls, store: MemoryStore, ownership: RunOwnership, *, max_parallel_tools: int
    ) -> Self:
        validate_limit(max_parallel_tools)
        repo = cls(store, ownership)
        async with store._boundary():
            repo._authorize()
            data = store._tools.get(ownership.run_id)
            if data is None:
                store._tools[ownership.run_id] = _StoredRunTools(
                    max_parallel_tools, asyncio.Condition(store._boundary())
                )
            elif data.limit != max_parallel_tools:
                raise ToolExecutionConflict("Run tool limit already fixed")
        return repo

    def _authorize(self) -> datetime:
        state = self._store._read(self._owner.run_id)
        now = self._store._now()
        authorize(state, self._owner, now)
        return now

    def _partition(self) -> tuple[_StoredRunTools, datetime]:
        now = self._authorize()
        return self._store._tools[self._owner.run_id], now

    async def tool_version(self) -> int:
        async with self._store._boundary():
            data, _ = self._partition()
            return data.version

    async def wait_for_tool_change(self, *, after: int) -> None:
        async with self._store._boundary():
            data, _ = self._partition()
            await data.changed.wait_for(lambda: data.version > after)
            self._authorize()

    async def list_attempts(
        self, call_id: Identifier
    ) -> tuple[ToolExecutionAttempt, ...]:
        async with self._store._boundary():
            data, _ = self._partition()
            stored = data.calls.get(call_id)
            return (
                tuple(a.model_copy(deep=True) for a in stored.attempts)
                if stored
                else ()
            )

    async def get_many(self, call_ids: tuple[str, ...]) -> dict[str, ToolExecution]:
        async with self._store._boundary():
            data, _ = self._partition()
            return {
                key: data.calls[key].current.model_copy(deep=True)
                for key in call_ids
                if key in data.calls
            }

    async def list_unresolved(self) -> list[ToolExecution]:
        async with self._store._boundary():
            self._authorize()
            data = self._store._tools.get(self._owner.run_id)
            if data is None:
                return []
            return [
                entry.current.model_copy(deep=True)
                for entry in data.calls.values()
                if entry.current.record.status
                in (Status.PENDING, Status.RUNNING, Status.RETRYING, Status.UNKNOWN)
            ]

    @property
    def _verifier(self) -> ToolVerifier | None:
        return self._store._tool_verifier

    @asynccontextmanager
    async def _change(
        self, call_id: Identifier, *, capacity: bool = False
    ) -> AsyncIterator[ToolChange]:
        async with self._store._boundary():
            data, now = self._partition()
            entry = data.calls.get(call_id)
            available = (
                capacity
                and sum(
                    item.current.record.status in (Status.RUNNING, Status.UNKNOWN)
                    for item in data.calls.values()
                )
                < data.limit
            )
            change = ToolChange(now, entry.current if entry else None, available)
            yield change
            if change.updated is not None:
                data.publish(change.updated)


@dataclass(frozen=True, slots=True, repr=False)
class TerminalTools(TerminalToolOperations):
    _runs: InMemoryRunRepository

    @property
    def _store(self) -> MemoryStore:
        if not self._runs._can_manage():
            raise PermissionError("Management handle required")
        return self._runs._store

    @property
    def _terminal_verifier(self) -> ToolVerifier | None:
        return self._store._tool_verifier

    async def list_unresolved(self, run_id: Identifier) -> list[ToolExecution]:
        async with self._store._boundary():
            require_terminal(self._store._read(run_id))
            data = self._store._tools.get(run_id)
            if not data:
                return []
            return [
                item.current.model_copy(deep=True)
                for item in data.calls.values()
                if item.current.record.status in (Status.RUNNING, Status.UNKNOWN)
            ]

    @asynccontextmanager
    async def _terminal_change(
        self, run_id: Identifier, call_id: Identifier
    ) -> AsyncIterator[ToolChange]:
        async with self._store._boundary():
            require_terminal(self._store._read(run_id))
            data = self._store._tools.get(run_id)
            if not data or call_id not in data.calls:
                raise ToolExecutionConflict("Missing tool execution")
            change = ToolChange(self._store._now(), data.calls[call_id].current)
            yield change
            if change.updated is not None:
                data.publish(change.updated)
