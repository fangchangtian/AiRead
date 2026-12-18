"""Explicit versioned codecs for workflows opting into input recovery."""

from copy import deepcopy
from typing import Generic, Protocol, Self, TypeVar, runtime_checkable

from pydantic import BaseModel, ConfigDict, TypeAdapter

from ai_read_harness.checkpoints import (
    InvalidCheckpoint,
    RecoveryIncompatible,
    WorkflowIdentity,
)
from ai_read_harness.checkpoints.snapshots import RecoverySnapshot
from ai_read_harness.contracts import Contract, Identifier, JSONObject, canonical_json
from ai_read_harness.run.models import RunRecord
from ai_read_harness.run.ownership import RunOwnership

T = TypeVar("T")
M = TypeVar("M", bound=BaseModel)
_OBJECT = TypeAdapter(JSONObject, config=ConfigDict(strict=True, allow_inf_nan=False))


class WorkflowInputCodec(Protocol[T]):
    @property
    def version(self) -> Identifier: ...
    def encode(self, value: T) -> JSONObject: ...
    def decode(self, payload: JSONObject) -> T: ...


class PydanticInputCodec(Generic[M]):
    def __init__(self, model: type[M], *, version: Identifier):
        self._model = model
        self._version = TypeAdapter(Identifier).validate_python(version, strict=True)

    @property
    def version(self) -> Identifier:
        return self._version

    def encode(self, value: M) -> JSONObject:
        if type(value) is not self._model:
            raise TypeError("Wrong Workflow input model")
        return _OBJECT.validate_python(
            value.model_dump(
                mode="json", round_trip=True, by_alias=True, warnings="error"
            )
        )

    def decode(self, payload: JSONObject) -> M:
        return self._model.model_validate_json(canonical_json(payload), strict=True)


class EncodedWorkflowInput(Contract):
    codec_version: Identifier
    payload: JSONObject

    def decode(self, codec: WorkflowInputCodec[T]) -> T:
        if self.codec_version != codec.version:
            raise RecoveryIncompatible("Workflow input codec version changed")
        value = codec.decode(deepcopy(self.payload))
        if canonical_json(
            _OBJECT.validate_python(codec.encode(value))
        ) != canonical_json(self.payload):
            raise InvalidCheckpoint("Workflow input codec did not round-trip")
        return value


class WorkflowInputSnapshot(RecoverySnapshot):
    workflow: WorkflowIdentity
    codec_version: Identifier
    payload: JSONObject

    @classmethod
    def create(cls, run: RunRecord, encoded: EncodedWorkflowInput) -> Self:
        return cls._seal(
            run_id=run.run_id,
            created_at=run.created_at,
            workflow=run.workflow,
            **encoded.model_dump(),
        )

    def restore(
        self,
        *,
        run: RunRecord,
        workflow: WorkflowIdentity,
        codec: WorkflowInputCodec[T],
    ) -> T:
        checked = self.read(self.model_dump_json(), run_id=run.run_id)
        if checked.workflow != run.workflow or checked.created_at != run.created_at:
            raise InvalidCheckpoint("Workflow input does not belong to this Run")
        checked.workflow.require_compatible(workflow)
        try:
            return EncodedWorkflowInput(
                codec_version=checked.codec_version, payload=checked.payload
            ).decode(codec)
        except (ValueError, TypeError, KeyError) as exc:
            raise InvalidCheckpoint("Cannot decode saved Workflow input") from exc


@runtime_checkable
class WorkflowInputRepository(Protocol):
    async def create_with_input(
        self,
        *,
        run_id: Identifier,
        workflow: WorkflowIdentity,
        effective_timeout_seconds: float | None,
        encoded: EncodedWorkflowInput,
    ) -> RunRecord: ...

    async def load_workflow_input(
        self, ownership: RunOwnership
    ) -> WorkflowInputSnapshot | None: ...
