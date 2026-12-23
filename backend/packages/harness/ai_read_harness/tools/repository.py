"""Attempt-bound storage port. Only the host binds authority and supplies evidence."""

from typing import Protocol, runtime_checkable
from uuid import UUID

from pydantic import JsonValue

from ai_read_harness.contracts import Contract, Identifier
from ai_read_harness.run.ownership import RunOwnership

from .execution import (
    ToolAttemptStatus,
    ToolExecution,
    ToolExecutionAttempt,
    ToolExecutionIntent,
    ToolExecutionStatus,
)


class ToolAttemptOutcome(Contract):
    """Facts about the active attempt. A retry request still requires policy permission."""

    status: ToolAttemptStatus
    result: JsonValue = None
    error_code: Identifier | None = None
    error_message: str | None = None
    retry: bool = False


class ToolResolution(Contract):
    """Trusted evidence that the original operation ended. RETRYING certifies no effect."""

    attempt_id: UUID
    outcome: ToolExecutionStatus
    result: JsonValue = None
    error_code: Identifier | None = None


class ToolVerifier(Protocol):
    async def __call__(self, execution: ToolExecution) -> ToolResolution | None:
        """Return None unless termination and the business outcome are verified."""
        ...


class ToolExecutionRepository(Protocol):
    """Bound to one Run ownership. Every write fences authority and compares stored state."""

    async def get(self, call_id: Identifier) -> ToolExecution | None: ...

    async def register(self, intent: ToolExecutionIntent) -> ToolExecution: ...

    async def claim(self, expected: ToolExecution) -> ToolExecution | None:
        """Return None only for capacity. RUNNING and UNKNOWN both reserve slots."""
        ...

    async def settle(
        self, expected: ToolExecution, outcome: ToolAttemptOutcome
    ) -> ToolExecution: ...

    async def cancel_waiting(self, expected: ToolExecution) -> ToolExecution: ...

    async def list_unresolved(self) -> list[ToolExecution]: ...

    async def list_attempts(
        self, call_id: Identifier
    ) -> tuple[ToolExecutionAttempt, ...]: ...

    async def mark_lost(self, expected: ToolExecution) -> ToolExecution: ...

    async def reconcile(self, expected: ToolExecution) -> ToolExecution:
        """Use host-provided evidence outside the write transaction and fence again."""
        ...


@runtime_checkable
class ToolBatchReader(Protocol):
    async def get_many(self, call_ids: tuple[str, ...]) -> dict[str, ToolExecution]:
        """Read existing facts under current ownership, without registration or dispatch."""
        ...


@runtime_checkable
class ToolChangeNotifier(Protocol):
    async def tool_version(self) -> int: ...

    async def wait_for_tool_change(self, *, after: int) -> None: ...


@runtime_checkable
class ToolRecovery(Protocol):
    async def recover_tool_attempts(self, ownership: RunOwnership) -> frozenset[UUID]:
        """Fence inherited calls without dispatch. Return checked, unverified attempt IDs."""
        ...


@runtime_checkable
class ToolRepositoryBinder(Protocol):
    async def bind_tools(
        self, ownership: RunOwnership, *, max_parallel_tools: int
    ) -> ToolExecutionRepository: ...
