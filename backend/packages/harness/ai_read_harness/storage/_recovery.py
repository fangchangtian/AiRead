"""One Agent identity per Run. Never repair or replace an existing snapshot."""

from abc import ABC, abstractmethod
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime

from ai_read_harness.agent.config import AgentConfig
from ai_read_harness.agent.identity import RecoveryIdentity, identity_digests
from ai_read_harness.agent.recovery import AgentRecoverySnapshot
from ai_read_harness.checkpoints import (
    CheckpointConflict,
    CheckpointKey,
    CheckpointRef,
    CheckpointScope,
    CheckpointSnapshot,
    RecoveryIncompatible,
    RecoveryResourceMissing,
)
from ai_read_harness.checkpoints.snapshots import RecoverySnapshot
from ai_read_harness.run.ownership import RunOwnership


class EntryEvidence(RecoverySnapshot):
    position: CheckpointRef
    head_digest: str
    identity_digests: dict[str, str]


@dataclass(slots=True)
class SnapshotChange:
    now: datetime
    raw: str | None
    insert: str | None = None
    position: CheckpointRef | None = None
    digests: dict[str, str] | None = None

    def resolve_entry(
        self,
        owner: RunOwnership,
        *,
        recorded: bool,
        evidence: str | None,
        head: CheckpointSnapshot | None,
        conflicts: bool,
    ) -> str | None:
        """Return sealed evidence for a declaration, or None to consume on insert."""
        if recorded and evidence is None:
            raise RecoveryResourceMissing("Agent snapshot missing after entry")
        if self.position is None and not recorded:
            if owner.attempt != 1:
                raise RecoveryResourceMissing("Missing proof of first Agent entry")
            return None
        if conflicts:
            raise CheckpointConflict(
                "Agent, tool or material facts contradict first entry"
            )
        if head is None or head.attempt != 1:
            raise RecoveryResourceMissing("Missing original Workflow checkpoint")
        if self.position is not None and self.position != head.ref:
            raise CheckpointConflict("Workflow position changed before declaration")
        if evidence is not None:
            saved = EntryEvidence.read(evidence, run_id=owner.run_id)
            if saved.position != head.ref or saved.head_digest != head.content_digest:
                raise CheckpointConflict("Workflow advanced after entry declaration")
            if saved.identity_digests != self.digests:
                raise RecoveryIncompatible("Agent identity changed before first entry")
            return evidence if self.position is not None else None
        return EntryEvidence._seal(
            run_id=owner.run_id,
            created_at=self.now,
            position=head.ref,
            head_digest=head.content_digest,
            identity_digests=self.digests,
        ).model_dump_json()


class AgentSnapshotOperations(ABC):
    _owner: RunOwnership

    @abstractmethod
    def _change(self) -> AbstractAsyncContextManager[SnapshotChange]: ...

    async def record_before_entry(
        self, *, position: CheckpointRef, identity: RecoveryIdentity
    ) -> None:
        async with self._change() as change:
            if self._owner.attempt != 1 or change.raw is not None:
                raise CheckpointConflict(
                    "Cannot declare first entry after takeover or initialization"
                )
            position.require_key(
                CheckpointKey(run_id=self._owner.run_id, scope=CheckpointScope.WORKFLOW)
            )
            change.position = position
            change.digests = identity_digests(identity)

    async def load(self) -> AgentRecoverySnapshot | None:
        async with self._change() as change:
            if change.raw is None:
                return None
            return AgentRecoverySnapshot.read(change.raw, run_id=self._owner.run_id)

    async def commit(
        self, *, config: AgentConfig, identity: RecoveryIdentity
    ) -> AgentRecoverySnapshot:
        async with self._change() as change:
            key = self._owner.run_id
            saved = (
                AgentRecoverySnapshot.read(change.raw, run_id=key)
                if change.raw is not None
                else None
            )
            candidate = AgentRecoverySnapshot.create(
                run_id=key,
                created_at=saved.created_at if saved else change.now,
                config=config,
                identity=identity,
            )
            if saved:
                if saved.content_digest != candidate.content_digest:
                    raise CheckpointConflict("Agent recovery snapshot already fixed")
                return saved
            change.digests = candidate.identity_digests
            change.insert = candidate.model_dump_json()
            return candidate
