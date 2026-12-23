"""Run submission options and authoritative lifecycle snapshots."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.contracts import Contract, Identifier, NonnegativeInt

from .lifecycle import RunStatus, resolve_run_status
from .result import RunFailure


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


UTCTime = Annotated[AwareDatetime, AfterValidator(_utc)]
TimeoutSeconds = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class RunOptions(Contract):
    run_id: Identifier | None = None
    timeout_seconds: TimeoutSeconds | None = None

    @property
    def inherits_timeout(self) -> bool:
        return "timeout_seconds" not in self.model_fields_set

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, RunOptions):
            return NotImplemented
        return super().__eq__(other) and self.inherits_timeout == other.inherits_timeout

    def __hash__(self) -> int:
        return hash((self.run_id, self.timeout_seconds, self.inherits_timeout))

    @model_serializer(mode="wrap")
    def serialize_options(self, handler: SerializerFunctionWrapHandler) -> dict:
        data = handler(self)
        if self.inherits_timeout:
            data.pop("timeout_seconds", None)
        return data


def run_deadline_at(started_at: datetime, seconds: float) -> datetime:
    """Round down to UTC storage precision so rounding never extends the budget."""
    try:
        micros = int(Decimal(str(seconds)) * 1_000_000)
        if micros <= 0:
            raise ValueError("Run timeout below storage precision")
        return started_at + timedelta(microseconds=micros)
    except OverflowError as error:
        raise ValueError("Run deadline outside datetime range") from error


class RunDispatchMode(StrEnum):
    DIRECT = "direct"
    SCHEDULED = "scheduled"


class RunRecord(Contract):
    dispatch_mode: RunDispatchMode = RunDispatchMode.DIRECT
    output_codec_version: Identifier | None = None
    run_id: Identifier
    workflow: WorkflowIdentity
    status: RunStatus
    last_attempt: NonnegativeInt
    created_at: UTCTime
    started_at: UTCTime | None
    ended_at: UTCTime | None
    effective_timeout_seconds: TimeoutSeconds | None
    deadline_at: UTCTime | None
    cancel_requested_at: UTCTime | None
    failure: RunFailure | None

    @model_validator(mode="after")
    def check_snapshot(self) -> Self:
        if (
            self.dispatch_mode is RunDispatchMode.SCHEDULED
            and self.output_codec_version is None
        ):
            raise ValueError("Scheduled Runs require durable output")
        started = self.started_at is not None
        if started != (self.last_attempt > 0):
            raise ValueError("First authorization and attempt number disagree")
        if self.status is RunStatus.QUEUED and started:
            raise ValueError("Queued run already started")
        if (
            self.status in (RunStatus.RUNNING, RunStatus.COMPLETED, RunStatus.TIMED_OUT)
            and not started
        ):
            raise ValueError("Run requires an authorized attempt")
        if self.status.terminal != (self.ended_at is not None):
            raise ValueError("Only terminal runs have an end time")
        if (self.status is RunStatus.FAILED) != (self.failure is not None):
            raise ValueError("Only failed runs have a failure summary")
        if self.started_at is not None and self.started_at < self.created_at:
            raise ValueError("Run starts before creation")
        first = self.started_at or self.created_at
        if self.cancel_requested_at is not None and self.cancel_requested_at < first:
            raise ValueError("Cancellation predates creation or authorization")
        if self.ended_at is not None and self.ended_at < first:
            raise ValueError("Run ends before creation or authorization")

        expected = None
        if self.effective_timeout_seconds is not None:
            # Even before acquisition, reject budgets already impossible to represent.
            candidate = run_deadline_at(first, self.effective_timeout_seconds)
            if started:
                expected = candidate
        if self.deadline_at != expected:
            raise ValueError("Deadline disagrees with the fixed Run budget")

        if self.ended_at is not None:
            resolved = resolve_run_status(
                RunStatus.RUNNING if started else RunStatus.QUEUED,
                authorized=True,
                now=self.ended_at,
                deadline_at=self.deadline_at,
                cancel_requested_at=self.cancel_requested_at,
                completed=self.status is RunStatus.COMPLETED,
                failed=self.status is RunStatus.FAILED,
            )
            if resolved is not self.status:
                raise ValueError(
                    "Terminal status conflicts with cancellation or deadline"
                )
        return self
