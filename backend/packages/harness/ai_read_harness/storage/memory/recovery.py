from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from ai_read_harness.checkpoints import CheckpointKey, CheckpointScope
from ai_read_harness.run.ownership import RunOwnership

from .._recovery import AgentSnapshotOperations, SnapshotChange
from .._runs import authorize
from .runs import InMemoryRunRepository


@dataclass(frozen=True, slots=True, repr=False)
class AgentSnapshots(AgentSnapshotOperations):
    _runs: InMemoryRunRepository
    _owner: RunOwnership

    @asynccontextmanager
    async def _change(self) -> AsyncIterator[SnapshotChange]:
        key = self._owner.run_id
        store = self._runs._store
        async with self._runs._operation(key) as active:
            authorize(active.state, self._owner, active.now)
            change = SnapshotChange(active.now, store._agent_snapshots.get(key))
            yield change
            if change.digests is None:
                return
            evidence = store._agent_entries.get(key)
            head = None
            conflicts = False
            if evidence is not None or change.position is not None:
                workflow = CheckpointKey(run_id=key, scope=CheckpointScope.WORKFLOW)
                head = (
                    self._runs.bind_checkpoints(self._owner)
                    ._read(active, workflow, None)
                    .head
                )
                conflicts = (
                    CheckpointKey(run_id=key, scope=CheckpointScope.AGENT)
                    in store._checkpoints
                    or bool(key in store._tools and store._tools[key].calls)
                    or any(k[0] == key for k in store._materials)
                )
            updated = change.resolve_entry(
                self._owner,
                recorded=key in store._agent_entries,
                evidence=evidence,
                head=head,
                conflicts=conflicts,
            )
            authorize(active.state, self._owner, store._now())
            store._agent_entries[key] = updated
            if change.insert is not None:
                store._agent_snapshots[key] = change.insert
