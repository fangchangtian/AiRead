"""Common CAS and idempotency decisions made under the Run authority lock."""

from abc import ABC, abstractmethod
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from pydantic import UUID4, PositiveInt, TypeAdapter

from ai_read_harness.checkpoints import (
    CheckpointCommitRecord,
    CheckpointConflict,
    CheckpointKey,
    CheckpointPayload,
    CheckpointRef,
    CheckpointScope,
    CheckpointSnapshot,
    InvalidCheckpoint,
    RecoveryResourceMissing,
    next_checkpoint_ref,
)
from ai_read_harness.checkpoints.repository import request_digest
from ai_read_harness.run.models import RunRecord
from ai_read_harness.run.ownership import RunOwnership
from ai_read_harness.workflows.inputs import WorkflowInputSnapshot

_ID = TypeAdapter(UUID4)
_REVISION = TypeAdapter(PositiveInt | None)


@dataclass(slots=True)
class CheckpointChange:
    now: datetime
    head: CheckpointSnapshot | None
    latest: CheckpointCommitRecord | None
    receipt: CheckpointCommitRecord | None
    pending: tuple[CheckpointCommitRecord, CheckpointSnapshot] | None = None

    def check(
        self,
        key: CheckpointKey,
        commit_id: UUID | None,
        run: RunRecord,
        foundation: str | None,
        *,
        writing: bool,
    ) -> None:
        head, latest = self.head, self.latest
        if (head is None) != (latest is None):
            raise InvalidCheckpoint("Missing latest checkpoint or commit record")
        if head is not None and latest is not None:
            head.ref.require_key(key)
            if (
                latest.ref != head.ref
                or latest.commit_id != head.commit_id
                or latest.attempt != head.attempt
                or latest.committed_at != head.committed_at
                or head.attempt > run.last_attempt
                or request_digest(
                    key, latest.commit_id, latest.expected_revision, head.payload
                )
                != latest.request_digest
            ):
                raise InvalidCheckpoint(
                    "Head does not match the latest confirmed commit"
                )
        if self.receipt is not None:
            self.receipt.ref.require_key(key)
            if (
                self.receipt.commit_id != commit_id
                or latest is None
                or self.receipt.ref.revision > latest.ref.revision
                or self.receipt.attempt > run.last_attempt
            ):
                raise InvalidCheckpoint("Mismatched checkpoint receipt")
        if head is None and not writing:
            return
        if foundation is None:
            raise RecoveryResourceMissing("Missing recovery snapshot for checkpoint")
        if key.scope is CheckpointScope.WORKFLOW:
            saved = WorkflowInputSnapshot.read(foundation, run_id=key.run_id)
            if saved.workflow != run.workflow or saved.created_at != run.created_at:
                raise InvalidCheckpoint("Workflow input belongs to a different Run")
        else:
            from ai_read_harness.agent.recovery import AgentRecoverySnapshot

            AgentRecoverySnapshot.read(foundation, run_id=key.run_id)


class CheckpointOperations(ABC):
    _owner: RunOwnership

    @abstractmethod
    def _change(
        self, key: CheckpointKey, commit_id: UUID | None, *, writing: bool = False
    ) -> AbstractAsyncContextManager[CheckpointChange]: ...

    async def load(self, scope: CheckpointScope) -> CheckpointSnapshot | None:
        key = CheckpointKey(run_id=self._owner.run_id, scope=scope)
        async with self._change(key, None) as change:
            return change.head

    async def get_commit(
        self, scope: CheckpointScope, *, commit_id: UUID4
    ) -> CheckpointCommitRecord | None:
        key = CheckpointKey(run_id=self._owner.run_id, scope=scope)
        async with self._change(
            key, _ID.validate_python(commit_id, strict=True)
        ) as change:
            return change.receipt

    async def commit(
        self,
        scope: CheckpointScope,
        *,
        commit_id: UUID4,
        expected_revision: int | None,
        payload: CheckpointPayload,
    ) -> CheckpointRef:
        key = CheckpointKey(run_id=self._owner.run_id, scope=scope)
        commit_id = _ID.validate_python(commit_id, strict=True)
        expected_revision = _REVISION.validate_python(expected_revision, strict=True)
        payload = CheckpointPayload.model_validate(payload.model_dump())
        digest = request_digest(key, commit_id, expected_revision, payload)
        async with self._change(key, commit_id, writing=True) as change:
            # Receipt lookup precedes CAS, including when later commits exist.
            if change.receipt is not None:
                if (
                    change.receipt.request_digest != digest
                    or change.receipt.expected_revision != expected_revision
                ):
                    raise CheckpointConflict(
                        "Commit ID already used for another request"
                    )
                return change.receipt.ref
            ref = next_checkpoint_ref(
                key,
                current=change.head.ref if change.head else None,
                expected_revision=expected_revision,
            )
            receipt = CheckpointCommitRecord(
                ref=ref,
                commit_id=commit_id,
                attempt=self._owner.attempt,
                expected_revision=expected_revision,
                request_digest=digest,
                committed_at=change.now,
            )
            change.pending = (receipt, CheckpointSnapshot.from_commit(receipt, payload))
            return ref
