"""Stable addressing for independently committed recovery scopes."""

from enum import StrEnum

from pydantic import PositiveInt

from ai_read_harness.contracts import Contract, Identifier

from .exceptions import CheckpointConflict, InvalidCheckpoint, RecoveryIncompatible


class CheckpointScope(StrEnum):
    WORKFLOW = "workflow"
    AGENT = "agent"


class CheckpointKey(Contract):
    run_id: Identifier
    scope: CheckpointScope


class CheckpointRef(Contract):
    key: CheckpointKey
    revision: PositiveInt

    def require_key(self, expected: CheckpointKey) -> None:
        """Storage must bind the loaded payload to this reference."""
        if self.key != expected:
            raise InvalidCheckpoint("Checkpoint belongs to another Run or scope")


class WorkflowIdentity(Contract):
    name: Identifier
    version: Identifier

    def require_compatible(self, current: "WorkflowIdentity") -> None:
        if self != current:
            raise RecoveryIncompatible("Workflow name or version changed")


def next_checkpoint_ref(
    key: CheckpointKey, *, current: CheckpointRef | None, expected_revision: int | None
) -> CheckpointRef:
    """Pure CAS precondition. Storage must check ownership and publish atomically."""
    if current is not None:
        current.require_key(key)
    if expected_revision is not None and (
        type(expected_revision) is not int or expected_revision < 1
    ):
        raise ValueError("Expected a positive revision or None for first creation")
    if (current.revision if current else None) != expected_revision:
        raise CheckpointConflict("Checkpoint revision changed")
    return CheckpointRef(
        key=key, revision=1 if current is None else current.revision + 1
    )
