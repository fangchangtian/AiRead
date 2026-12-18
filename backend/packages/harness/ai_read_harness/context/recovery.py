import json
from enum import StrEnum
from hashlib import sha256
from typing import Literal, Protocol, Self, TypeVar

from pydantic import Field, PositiveInt, model_validator

from ai_read_harness.checkpoints import InvalidCheckpoint, RecoveryIncompatible
from ai_read_harness.contracts import Contract, Identifier, JSONObject, canonical_json
from ai_read_harness.run.context import RunContext


def digest(data):
    return sha256(canonical_json(data).encode()).hexdigest()


class MaterialRecoveryMode(StrEnum):
    SNAPSHOT = "snapshot"
    VERSIONED = "versioned"
    REFRESH = "refresh"


class MaterialKey(Contract):
    run_id: Identifier
    model_step: PositiveInt | None
    provider_name: Identifier
    provider_input_fingerprint: Identifier


class MaterialSnapshot(Contract):
    schema_version: Literal[2] = 2
    key: MaterialKey
    mode: MaterialRecoveryMode
    provider_version: Identifier
    payload: JSONObject
    content_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    snapshot_digest: str = Field(pattern=r"^[0-9a-f]{64}$")

    @classmethod
    def create(
        cls,
        *,
        key: MaterialKey,
        mode: MaterialRecoveryMode,
        provider_version: str,
        payload: JSONObject,
        content_digest: str,
    ) -> Self:
        fields = dict(
            key=key,
            mode=mode,
            provider_version=provider_version,
            payload=payload,
            content_digest=content_digest,
        )
        checksum = digest(dict(fields, key=key.model_dump(), schema_version=2))
        return cls(**fields, snapshot_digest=checksum)

    @model_validator(mode="after")
    def verify(self) -> Self:
        if self.mode is MaterialRecoveryMode.REFRESH:
            raise ValueError("Refresh materials cannot be persisted")
        if self.mode is MaterialRecoveryMode.VERSIONED and not self.payload:
            raise ValueError("Missing material reference")
        if (
            self.mode is MaterialRecoveryMode.SNAPSHOT
            and digest(self.payload) != self.content_digest
        ):
            raise ValueError("Material content mismatch")
        if (
            digest(self.model_dump(mode="json", exclude={"snapshot_digest"}))
            != self.snapshot_digest
        ):
            raise ValueError("Material snapshot mismatch")
        return self

    @classmethod
    def checked(cls, raw: str, key: MaterialKey) -> Self:
        try:
            if type(json.loads(raw).get("schema_version")) is not int:
                raise ValueError("Missing material schema version")
            value = cls.model_validate_json(raw)
        except (ValueError, TypeError, AttributeError) as exc:
            raise InvalidCheckpoint("Material snapshot mismatch") from exc
        if (value.key.run_id, value.key.model_step, value.key.provider_name) != (
            key.run_id,
            key.model_step,
            key.provider_name,
        ):
            raise InvalidCheckpoint("Material belongs to another position")
        if value.key != key:
            raise RecoveryIncompatible("Material input fingerprint changed")
        return value


class MaterialRecovery(Protocol):
    """Bind a fresh handle to each attempt. Check Run ownership of every key.

    The backing store may be shared. Commit must atomically validate the bound
    attempt, cancellation and deadline before accepting the first snapshot.
    """

    @property
    def context(self) -> RunContext: ...

    async def load(self, key: MaterialKey) -> MaterialSnapshot | None: ...
    async def commit(self, snapshot: MaterialSnapshot) -> MaterialSnapshot:
        """Fence the attempt, atomically return the first accepted snapshot."""
        ...


T = TypeVar("T")


class MaterialCodec(Protocol[T]):
    def encode(self, result: T) -> JSONObject: ...
    def decode(self, data: JSONObject) -> T: ...
