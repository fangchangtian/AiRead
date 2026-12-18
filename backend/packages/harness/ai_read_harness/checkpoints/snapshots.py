"""Integrity and ownership checks for immutable JSON recovery snapshots."""

import json
from hashlib import sha256
from typing import Literal, Self

from pydantic import model_validator

from ai_read_harness.contracts import Contract, Identifier, canonical_json
from ai_read_harness.run.models import UTCTime

from .exceptions import InvalidCheckpoint


def _digest(data: dict) -> str:
    return sha256(canonical_json(data).encode()).hexdigest()


class RecoverySnapshot(Contract):
    schema_version: Literal[1]
    run_id: Identifier
    created_at: UTCTime
    content_digest: str

    @classmethod
    def _seal(cls, **fields) -> Self:
        # Hash the normalized JSON representation (including the owner and time).
        raw = cls.model_construct(schema_version=1, **fields)
        data = raw.model_dump(mode="json", exclude={"content_digest"}, warnings="error")
        return cls.model_validate_json(
            canonical_json({**data, "content_digest": _digest(data)})
        )

    @model_validator(mode="after")
    def check_digest(self) -> Self:
        if (
            _digest(self.model_dump(mode="json", exclude={"content_digest"}))
            != self.content_digest
        ):
            raise ValueError("Snapshot digest mismatch")
        return self

    @classmethod
    def read(cls, raw: str, *, run_id: Identifier) -> Self:
        try:
            value = cls.model_validate_json(raw)
            # Do not silently fill missing persisted fields from current defaults.
            if value.run_id != run_id or canonical_json(
                json.loads(raw)
            ) != canonical_json(value.model_dump(mode="json")):
                raise ValueError("Snapshot owner or schema mismatch")
            return value
        except (ValueError, TypeError, RecursionError) as exc:
            raise InvalidCheckpoint("Invalid recovery snapshot") from exc
