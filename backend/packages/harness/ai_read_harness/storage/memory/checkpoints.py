from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from uuid import UUID

from ai_read_harness.checkpoints import (
    CheckpointCommitRecord,
    CheckpointKey,
    CheckpointScope,
    CheckpointSnapshot,
    InvalidCheckpoint,
)
from ai_read_harness.run.ownership import RunOwnership

from .._checkpoints import CheckpointChange, CheckpointOperations
from .._runs import authorize
from .runs import InMemoryRunRepository


@dataclass(slots=True)
class CheckpointSeries:
    head: CheckpointSnapshot
    commits: dict[UUID, CheckpointCommitRecord] = field(default_factory=dict)


@dataclass(frozen=True, slots=True, repr=False)
class MemoryCheckpoints(CheckpointOperations):
    _runs: InMemoryRunRepository
    _owner: RunOwnership

    @asynccontextmanager
    async def _change(
        self, key: CheckpointKey, commit_id: UUID | None, *, writing: bool = False
    ) -> AsyncIterator[CheckpointChange]:
        store = self._runs._store
        async with self._runs._operation(key.run_id) as active:
            authorize(active.state, self._owner, active.now)
            series = store._checkpoints.get(key)
            change = self._read(active, key, commit_id, writing=writing)
            yield change
            if change.pending:
                record, new_head = change.pending
                authorize(active.state, self._owner, store._now())
                if series is None:
                    store._checkpoints[key] = CheckpointSeries(
                        new_head, {record.commit_id: record}
                    )
                else:
                    series.commits[record.commit_id] = record
                    series.head = new_head

    def _read(
        self,
        active,
        key: CheckpointKey,
        commit_id: UUID | None,
        *,
        writing: bool = False,
    ) -> CheckpointChange:
        store = self._runs._store
        series = store._checkpoints.get(key)
        head = latest = receipt = None
        if series is not None:
            if not series.commits:
                raise InvalidCheckpoint("Missing checkpoint history")
            try:
                head = CheckpointSnapshot.model_validate(series.head.model_dump())
                latest = CheckpointCommitRecord.model_validate(
                    next(reversed(series.commits.values())).model_dump()
                )
                if commit_id is not None and commit_id in series.commits:
                    receipt = CheckpointCommitRecord.model_validate(
                        series.commits[commit_id].model_dump()
                    )
            except (ValueError, TypeError, AttributeError) as exc:
                raise InvalidCheckpoint("Corrupt in-memory checkpoint") from exc
        change = CheckpointChange(active.now, head, latest, receipt)
        snapshots = (
            store._workflow_inputs
            if key.scope is CheckpointScope.WORKFLOW
            else store._agent_snapshots
        )
        change.check(
            key,
            commit_id,
            active.state.record,
            snapshots.get(key.run_id),
            writing=writing,
        )
        change.now = store._now()
        authorize(active.state, self._owner, change.now)
        return change
