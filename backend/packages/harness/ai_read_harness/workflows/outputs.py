"""Result codecs and sealed successful Workflow output, separate from checkpoints."""

from copy import deepcopy
from typing import Protocol, TypeVar

from ai_read_harness.checkpoints import (
    InvalidCheckpoint,
    RecoveryIncompatible,
    WorkflowIdentity,
)
from ai_read_harness.checkpoints.snapshots import RecoverySnapshot
from ai_read_harness.contracts import Identifier, JSONObject, canonical_json
from ai_read_harness.run.models import RunRecord

from .inputs import _OBJECT, M, PydanticInputCodec

T = TypeVar("T")


class WorkflowOutputCodec(Protocol[T]):
    @property
    def version(self) -> Identifier: ...
    def encode(self, value: T) -> JSONObject: ...
    def decode(self, payload: JSONObject) -> T: ...


class PydanticOutputCodec(PydanticInputCodec[M]):
    """Use the same strict Pydantic JSON representation in both directions."""


class WorkflowOutputSnapshot(RecoverySnapshot):
    workflow: WorkflowIdentity
    attempt: int
    codec_version: Identifier
    payload: JSONObject

    @classmethod
    def encode(cls, run: RunRecord, codec: WorkflowOutputCodec[T], output: T) -> str:
        snapshot = cls._seal(
            run_id=run.run_id,
            created_at=run.created_at,
            workflow=run.workflow,
            attempt=run.last_attempt,
            codec_version=codec.version,
            payload=_OBJECT.validate_python(codec.encode(output)),
        )
        snapshot.restore(run, codec)
        return snapshot.model_dump_json()

    def verify(self, run: RunRecord) -> None:
        if (
            self.run_id,
            self.created_at,
            self.workflow,
            self.attempt,
            self.codec_version,
        ) != (
            run.run_id,
            run.created_at,
            run.workflow,
            run.last_attempt,
            run.output_codec_version,
        ):
            raise InvalidCheckpoint("Output does not belong to the successful Attempt")

    def restore(self, run: RunRecord, codec: WorkflowOutputCodec[T]) -> T:
        self.verify(run)
        if codec.version != self.codec_version:
            raise RecoveryIncompatible("Output codec changed")
        value = codec.decode(deepcopy(self.payload))
        if canonical_json(
            _OBJECT.validate_python(codec.encode(value))
        ) != canonical_json(self.payload):
            raise InvalidCheckpoint("Output failed round-trip validation")
        return value
