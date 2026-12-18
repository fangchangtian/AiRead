from datetime import UTC, datetime
from enum import StrEnum
from typing import Self

from pydantic import AwareDatetime, PositiveInt, field_validator, model_validator

from ai_read_harness.contracts import Contract, Identifier


class RunAttemptOutcome(StrEnum):
    FINISHED = "finished"
    OWNERSHIP_LOST = "ownership_lost"
    RELEASED = "released"
    EXECUTION_FAILED = "execution_failed"
    TERMINATED = "terminated"


class RunAttemptRecord(Contract):
    """Confirmed history. An open record does not establish ownership."""

    run_id: Identifier
    attempt: PositiveInt
    started_at: AwareDatetime
    worker_id: Identifier | None = None
    ended_at: AwareDatetime | None = None
    outcome: RunAttemptOutcome | None = None
    error_code: Identifier | None = None

    @field_validator("started_at", "ended_at")
    @classmethod
    def as_utc(cls, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value is not None else None

    @model_validator(mode="after")
    def check_end(self) -> Self:
        if (self.ended_at is None) != (self.outcome is None):
            raise ValueError("End time and outcome must be recorded together")
        if self.ended_at is None and self.error_code is not None:
            raise ValueError("Open attempt cannot carry a final error")
        if self.ended_at is not None and self.ended_at < self.started_at:
            raise ValueError("Attempt ends before it starts")
        return self
