"""Shared transitions. Each adapter supplies a short, fenced transaction per change."""

from abc import ABC, abstractmethod
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from ai_read_harness.contracts import Identifier, same_contracts
from ai_read_harness.run.exceptions import (
    InvalidRunTransition,
    RunOwnershipLost,
)
from ai_read_harness.run.ownership import RunOwnership
from ai_read_harness.tools.exceptions import ToolExecutionConflict, ToolOutcomeUnknown
from ai_read_harness.tools.execution import (
    ToolAttemptStatus,
    ToolExecution,
    ToolExecutionIntent,
    ToolExecutionRecord,
)
from ai_read_harness.tools.execution import (
    ToolExecutionStatus as Status,
)
from ai_read_harness.tools.repository import (
    ToolAttemptOutcome,
    ToolResolution,
    ToolVerifier,
)

from ._runs import _StoredRun


def validate_limit(limit: int) -> None:
    if type(limit) is not int or not 1 <= limit <= 3:
        raise ValueError("Expected a tool limit from 1 to 3")


def require_terminal(state: _StoredRun) -> None:
    if not state.record.status.terminal or state.ownership is not None:
        raise InvalidRunTransition(
            "Independent tool verification requires a terminal Run"
        )


@dataclass(slots=True)
class ToolChange:
    now: datetime
    current: ToolExecution | None
    available: bool = False
    updated: ToolExecution | None = None

    def require(self, expected: ToolExecution) -> ToolExecution:
        if self.current is None or not same_contracts([self.current], [expected]):
            raise ToolExecutionConflict("Missing or stale tool execution")
        return self.current

    def publish(self, value: ToolExecution) -> ToolExecution:
        self.updated = ToolExecution.model_validate(value.model_dump())
        return self.updated.model_copy(deep=True)

    def resolve(
        self,
        expected: ToolExecution,
        evidence: ToolResolution | None,
        *,
        terminal: bool = False,
    ) -> ToolExecution:
        current = self.require(expected)
        if evidence is None:
            raise ToolOutcomeUnknown(call_id=current.record.call_id)
        proof = ToolResolution.model_validate(evidence.model_dump())
        if terminal and proof.outcome not in (Status.SUCCEEDED, Status.FAILED):
            raise ToolExecutionConflict("A terminal Run cannot retry a tool")
        return self.publish(
            current.reconcile(
                attempt_id=proof.attempt_id,
                outcome=proof.outcome,
                at=self.now,
                result=proof.result,
                error_code=proof.error_code,
                verified_not_applied=proof.outcome is Status.RETRYING,
            )
        )


class ToolOperations(ABC):
    _owner: RunOwnership

    @abstractmethod
    def _change(
        self, call_id: Identifier, *, capacity: bool = False
    ) -> AbstractAsyncContextManager[ToolChange]: ...

    @property
    @abstractmethod
    def _verifier(self) -> ToolVerifier | None: ...

    @abstractmethod
    async def list_unresolved(self) -> list[ToolExecution]: ...

    async def recover_inherited(self) -> frozenset[UUID]:
        # Persist all losses before the first potentially slow external lookup.
        unknown = []
        for item in await self.list_unresolved():
            if item.record.status not in (Status.RUNNING, Status.UNKNOWN):
                continue
            if item.latest is None or item.latest.run_attempt >= self._owner.attempt:
                raise ToolExecutionConflict("Expected a prior Run attempt")
            if item.record.status is Status.RUNNING:
                item = await self.mark_lost(item)
            unknown.append(item)

        if self._verifier is None:
            return frozenset()
        unverified = set()
        for item in unknown:
            try:
                await self.reconcile(item)
            except ToolOutcomeUnknown:
                assert item.latest is not None
                unverified.add(item.latest.attempt_id)
        return frozenset(unverified)

    async def get(self, call_id: Identifier) -> ToolExecution | None:
        async with self._change(call_id) as change:
            return change.current.model_copy(deep=True) if change.current else None

    async def register(self, intent: ToolExecutionIntent) -> ToolExecution:
        async with self._change(intent.call_id) as change:
            if intent.run_id != self._owner.run_id:
                raise ToolExecutionConflict("Intent belongs to another Run")
            fields = ToolExecutionIntent.model_validate(intent.model_dump())
            pending = ToolExecutionRecord(**fields.model_dump(), created_at=change.now)
            if change.current is not None:
                if not change.current.record.same_intent(pending):
                    raise ToolExecutionConflict("Tool intent mismatch")
                return change.current.model_copy(deep=True)
            return change.publish(ToolExecution(record=pending))

    async def claim(self, expected: ToolExecution) -> ToolExecution | None:
        async with self._change(expected.record.call_id, capacity=True) as change:
            current = change.require(expected)
            if current.record.status not in (Status.PENDING, Status.RETRYING):
                raise ToolExecutionConflict("Tool call is not waiting")
            if not change.available:
                return None
            return change.publish(
                current.start(run_attempt=self._owner.attempt, at=change.now)
            )

    async def settle(
        self, expected: ToolExecution, outcome: ToolAttemptOutcome
    ) -> ToolExecution:
        async with self._change(expected.record.call_id) as change:
            current = change.require(expected)
            if (
                current.latest is None
                or current.latest.run_attempt != self._owner.attempt
            ):
                raise ToolExecutionConflict("Attempt is not owned by this Run attempt")
            facts = ToolAttemptOutcome.model_validate(outcome.model_dump())
            return change.publish(
                current.settle(
                    attempt_id=current.latest.attempt_id,
                    run_attempt=self._owner.attempt,
                    at=change.now,
                    **facts.model_dump(),
                )
            )

    async def cancel_waiting(self, expected: ToolExecution) -> ToolExecution:
        async with self._change(expected.record.call_id) as change:
            return change.publish(
                change.require(expected).cancel_waiting(at=change.now)
            )

    async def mark_lost(self, expected: ToolExecution) -> ToolExecution:
        async with self._change(expected.record.call_id) as change:
            return change.publish(
                change.require(expected).mark_lost(
                    successor_run_attempt=self._owner.attempt
                )
            )

    async def reconcile(self, expected: ToolExecution) -> ToolExecution:
        async with self._change(expected.record.call_id) as change:
            snapshot = change.require(expected).model_copy(deep=True)
            if snapshot.record.status is not Status.UNKNOWN:
                raise ToolExecutionConflict("Only unknown calls require verification")
        verifier = self._verifier
        evidence = await verifier(snapshot.model_copy(deep=True)) if verifier else None
        async with self._change(snapshot.record.call_id) as change:
            return change.resolve(snapshot, evidence)


class TerminalToolOperations(ABC):
    """Management-only resolution. Never grants a new attempt or dispatches a tool."""

    @abstractmethod
    def _terminal_change(
        self, run_id: Identifier, call_id: Identifier
    ) -> AbstractAsyncContextManager[ToolChange]: ...

    @property
    @abstractmethod
    def _terminal_verifier(self) -> ToolVerifier | None: ...

    async def reconcile_terminal_tool(
        self, run_id: Identifier, call_id: Identifier
    ) -> ToolExecution:
        async with self._terminal_change(run_id, call_id) as change:
            current = change.current
            if current is None:
                raise ToolExecutionConflict("Missing tool execution")
            if current.record.status is Status.RUNNING:
                # The Run is closed. Do not fabricate a successor or a finish time.
                active = current.latest
                assert active is not None
                current = change.publish(
                    current.settle(
                        attempt_id=active.attempt_id,
                        run_attempt=active.run_attempt,
                        status=ToolAttemptStatus.UNKNOWN,
                        at=None,
                        error_code=RunOwnershipLost.code,
                    )
                )
            if current.record.status is not Status.UNKNOWN:
                raise ToolExecutionConflict("Expected an unresolved dispatched tool")
            snapshot = current.model_copy(deep=True)
        verifier = self._terminal_verifier
        evidence = await verifier(snapshot.model_copy(deep=True)) if verifier else None
        async with self._terminal_change(run_id, call_id) as change:
            return change.resolve(snapshot, evidence, terminal=True)
