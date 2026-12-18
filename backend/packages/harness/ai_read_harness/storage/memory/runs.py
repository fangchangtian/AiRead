"""Memory operations share one short store-local critical section."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.contracts import Identifier
from ai_read_harness.run.attempt import RunAttemptRecord
from ai_read_harness.run.exceptions import RunAlreadyExists
from ai_read_harness.run.lifecycle import RunStatus
from ai_read_harness.run.models import RunRecord
from ai_read_harness.run.ownership import RunOwnership
from ai_read_harness.workflows.inputs import EncodedWorkflowInput, WorkflowInputSnapshot

from .._runs import _Change, _RunOperations, _StoredRun
from .state import MemoryStore

if TYPE_CHECKING:
    from ai_read_harness.run.context import RunContext

    from .checkpoints import MemoryCheckpoints
    from .materials import MemoryMaterials
    from .recovery import AgentSnapshots
    from .tools import InMemoryToolExecutionRepository, TerminalTools


class InMemoryRunRepository(_RunOperations):
    """A direct execution handle. Supply the same store to share Run facts."""

    def __init__(self, store: MemoryStore | None = None) -> None:
        self._store = store if store is not None else MemoryStore()

    async def bind_tools(
        self, ownership: RunOwnership, *, max_parallel_tools: int
    ) -> "InMemoryToolExecutionRepository":
        from .tools import InMemoryToolExecutionRepository

        return await InMemoryToolExecutionRepository.bind(
            self._store, ownership, max_parallel_tools=max_parallel_tools
        )

    def bind_material_recovery(
        self, ownership: RunOwnership, *, context: "RunContext", agent: bool = True
    ) -> "MemoryMaterials":
        from .materials import MemoryMaterials

        return MemoryMaterials(ownership, context, agent, self)

    def bind_checkpoints(self, ownership: RunOwnership) -> "MemoryCheckpoints":
        from .checkpoints import MemoryCheckpoints

        return MemoryCheckpoints(self, ownership)

    def bind_agent_recovery(self, ownership: RunOwnership) -> "AgentSnapshots":
        from .recovery import AgentSnapshots

        return AgentSnapshots(self, ownership)

    async def _create(
        self,
        *,
        run_id: Identifier,
        workflow: WorkflowIdentity,
        effective_timeout_seconds: float | None,
        encoded: EncodedWorkflowInput | None,
    ) -> RunRecord:
        store = self._store
        async with store._boundary():
            if run_id in store._runs:
                raise RunAlreadyExists(run_id)
            record = RunRecord(
                run_id=run_id,
                workflow=workflow,
                status=RunStatus.QUEUED,
                last_attempt=0,
                created_at=store._now(),
                started_at=None,
                ended_at=None,
                effective_timeout_seconds=effective_timeout_seconds,
                deadline_at=None,
                cancel_requested_at=None,
                failure=None,
            )
            if encoded is not None:
                snapshot = WorkflowInputSnapshot.create(record, encoded)
                store._workflow_inputs[run_id] = snapshot.model_dump_json()
            return store._commit(_StoredRun(record))

    async def load_workflow_input(
        self, ownership: RunOwnership
    ) -> WorkflowInputSnapshot | None:
        from .._runs import authorize

        async with self._operation(ownership.run_id) as change:
            authorize(change.state, ownership, change.now)
            raw = self._store._workflow_inputs.get(ownership.run_id)
            return (
                WorkflowInputSnapshot.read(raw, run_id=ownership.run_id)
                if raw is not None
                else None
            )

    async def wait_for_change(self, run_id: Identifier, *, after: int) -> int:
        return await self._store._wait_for_change(run_id, after)

    async def get(self, run_id: Identifier) -> RunRecord:
        async with self._store._boundary():
            return self._store._read(run_id).record

    def terminal_tools(self) -> "TerminalTools":
        if not self._can_manage():
            raise PermissionError(
                "Independent tool verification requires a host management handle"
            )
        from .tools import TerminalTools

        return TerminalTools(self)

    def _can_manage(self) -> bool:
        return self is self._store._manager

    @asynccontextmanager
    async def _operation(self, run_id: Identifier) -> AsyncIterator[_Change]:
        async with self._store._boundary():
            state = self._store._read(run_id)
            change = _Change(state, self._store._now())
            yield change
            if change.state is not state:
                self._store._commit(change.state)

    async def list_attempts(self, run_id: Identifier) -> tuple[RunAttemptRecord, ...]:
        async with self._store._boundary():
            return self._store._read(run_id).attempts
