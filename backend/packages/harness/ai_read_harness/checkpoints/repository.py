"""Opaque, versioned checkpoints. Only the owning domain decodes payload bytes."""

from datetime import UTC, datetime
from hashlib import sha256
from typing import Annotated, Protocol, Self
from uuid import UUID

from pydantic import (
    UUID4,
    AfterValidator,
    AwareDatetime,
    ConfigDict,
    Field,
    PositiveInt,
    field_validator,
    model_validator,
)

from ai_read_harness.contracts import Contract, Identifier, canonical_json

from .contracts import CheckpointKey, CheckpointRef, CheckpointScope

_Time = Annotated[AwareDatetime, AfterValidator(lambda value: value.astimezone(UTC))]
_Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class CheckpointPayload(Contract):
    model_config = ConfigDict(ser_json_bytes="base64", val_json_bytes="base64")
    format: Identifier
    version: Identifier
    data: bytes = Field(repr=False)

    @field_validator("format")
    @classmethod
    def reject_pickle(cls, value: str) -> str:
        if "pickle" in value.casefold():
            raise ValueError("Pickle is not a checkpoint format")
        return value


def _digest(payload: CheckpointPayload, **metadata) -> str:
    # Canonical JSON cannot contain a literal NUL, so the byte boundary is unambiguous.
    header = canonical_json(
        dict(metadata, format=payload.format, version=payload.version)
    )
    digest = sha256(header.encode("utf-8"))
    digest.update(b"\0")
    digest.update(payload.data)
    return digest.hexdigest()


def request_digest(
    key: CheckpointKey,
    commit_id: UUID,
    expected_revision: int | None,
    payload: CheckpointPayload,
) -> str:
    return _digest(
        payload,
        kind="request-v1",
        key=key.model_dump(mode="json"),
        commit_id=str(commit_id),
        expected_revision=expected_revision,
    )


class _Commit(Contract):
    ref: CheckpointRef
    commit_id: UUID4
    attempt: PositiveInt
    committed_at: _Time


class CheckpointCommitRecord(_Commit):
    expected_revision: PositiveInt | None
    request_digest: _Digest

    @model_validator(mode="after")
    def validate_revision(self) -> Self:
        if self.ref.revision != (self.expected_revision or 0) + 1:
            raise ValueError("Commit predecessor mismatch")
        return self


class CheckpointSnapshot(_Commit):
    payload: CheckpointPayload
    content_digest: _Digest

    @staticmethod
    def digest_for(
        ref: CheckpointRef,
        commit_id: UUID,
        attempt: int,
        committed_at: datetime,
        payload: CheckpointPayload,
    ) -> str:
        return _digest(
            payload,
            kind="snapshot-v1",
            ref=ref.model_dump(mode="json"),
            commit_id=str(commit_id),
            attempt=attempt,
            committed_at=committed_at.astimezone(UTC).isoformat(
                timespec="microseconds"
            ),
        )

    @classmethod
    def from_commit(
        cls, record: CheckpointCommitRecord, payload: CheckpointPayload
    ) -> Self:
        fields = record.model_dump(exclude={"expected_revision", "request_digest"})
        digest = cls.digest_for(
            record.ref, record.commit_id, record.attempt, record.committed_at, payload
        )
        return cls(**fields, payload=payload, content_digest=digest)

    @model_validator(mode="after")
    def check_integrity(self) -> Self:
        if self.content_digest != self.digest_for(
            self.ref, self.commit_id, self.attempt, self.committed_at, self.payload
        ):
            raise ValueError("Checkpoint digest mismatch")
        return self


class CheckpointRepository(Protocol):
    """Bound to one grant. Only the latest full checkpoint can be loaded."""

    async def load(self, scope: CheckpointScope) -> CheckpointSnapshot | None: ...

    async def commit(
        self,
        scope: CheckpointScope,
        *,
        commit_id: UUID4,
        expected_revision: int | None,
        payload: CheckpointPayload,
    ) -> CheckpointRef: ...

    async def get_commit(
        self, scope: CheckpointScope, *, commit_id: UUID4
    ) -> CheckpointCommitRecord | None: ...
