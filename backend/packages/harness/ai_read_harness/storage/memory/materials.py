from contextlib import asynccontextmanager
from dataclasses import dataclass

from .._materials import MaterialChange, MaterialOperations
from .._runs import authorize
from .runs import InMemoryRunRepository


@dataclass(frozen=True, slots=True, repr=False)
class MemoryMaterials(MaterialOperations):
    _runs: InMemoryRunRepository

    @asynccontextmanager
    async def _change(self, key):
        store = self._runs._store
        pos = (key.run_id, key.model_step, key.provider_name)
        async with self._runs._operation(key.run_id) as active:
            authorize(active.state, self._owner, active.now)
            self._foundation(store._agent_snapshots.get(key.run_id))
            change = MaterialChange(store._materials.get(pos))
            yield change
            authorize(active.state, self._owner, store._now())
            if change.insert is not None:
                store._materials[pos] = change.insert.model_dump_json()
