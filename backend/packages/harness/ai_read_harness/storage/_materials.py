"""One immutable intent per material position, independent of Run attempt."""

from abc import ABC, abstractmethod
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass

from ai_read_harness.checkpoints import (
    CheckpointConflict,
    InvalidCheckpoint,
    RecoveryIncompatible,
    RecoveryResourceMissing,
)
from ai_read_harness.context.recovery import (
    MaterialKey,
    MaterialRecoveryMode,
    MaterialSnapshot,
)
from ai_read_harness.run.context import RunContext
from ai_read_harness.run.ownership import RunOwnership


@dataclass(slots=True)
class MaterialChange:
    raw: str | None
    insert: MaterialSnapshot | None = None


@dataclass(frozen=True, slots=True, repr=False)
class MaterialOperations(ABC):
    _owner: RunOwnership
    context: RunContext
    _agent: bool

    def __post_init__(self):
        if type(self._agent) is not bool or (
            self._owner.run_id,
            self._owner.attempt,
        ) != (self.context.run_id, self.context.attempt):
            raise InvalidCheckpoint("Material handle belongs to a different Attempt")

    def _foundation(self, raw: str | None):
        if self._agent:
            if raw is None:
                raise RecoveryResourceMissing("Agent recovery snapshot required")
            from ai_read_harness.agent.recovery import AgentRecoverySnapshot

            AgentRecoverySnapshot.read(raw, run_id=self._owner.run_id)

    @abstractmethod
    def _change(
        self, key: MaterialKey
    ) -> AbstractAsyncContextManager[MaterialChange]: ...

    def _check(self, key: MaterialKey):
        if key.run_id != self._owner.run_id:
            raise InvalidCheckpoint("Material belongs to another Run")

    async def load(self, key: MaterialKey) -> MaterialSnapshot | None:
        self._check(key)
        async with self._change(key) as change:
            return (
                MaterialSnapshot.checked(change.raw, key)
                if change.raw is not None
                else None
            )

    async def commit(self, snapshot: MaterialSnapshot) -> MaterialSnapshot:
        key = snapshot.key
        self._check(key)
        candidate = MaterialSnapshot.checked(snapshot.model_dump_json(), key)
        async with self._change(key) as change:
            if change.raw is None:
                change.insert = candidate
                return candidate
            saved = MaterialSnapshot.checked(change.raw, key)
            if (saved.mode, saved.provider_version) != (
                candidate.mode,
                candidate.provider_version,
            ):
                raise RecoveryIncompatible("Provider mode or version changed")
            if (
                saved.mode is MaterialRecoveryMode.VERSIONED
                and saved.snapshot_digest != candidate.snapshot_digest
            ):
                raise CheckpointConflict("Conflicting material version")
            return saved
