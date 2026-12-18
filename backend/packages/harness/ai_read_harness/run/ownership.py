"""Trusted attempt handoff. A snapshot alone never authorizes a protected write."""

from typing import Self

from pydantic import UUID4, ConfigDict, Field, PositiveInt, model_validator

from ai_read_harness.contracts import Contract, Identifier

from .lifecycle import RunStatus
from .models import RunRecord, TimeoutSeconds, UTCTime


class RunOwnership(Contract):
    model_config = ConfigDict(hide_input_in_errors=True)

    run_id: Identifier
    attempt: PositiveInt
    ownership_id: UUID4 = Field(repr=False, exclude=True)
    lease_until: UTCTime | None


class ClaimedAttempt(Contract):
    model_config = ConfigDict(hide_input_in_errors=True)

    run: RunRecord
    ownership: RunOwnership
    lease_seconds: TimeoutSeconds | None

    @model_validator(mode="after")
    def check_grant(self) -> Self:
        if (
            self.run.status is not RunStatus.RUNNING
            or self.run.cancel_requested_at is not None
        ):
            raise ValueError(
                "New grants require a running Run without pending cancellation"
            )
        if (self.run.run_id, self.run.last_attempt) != (
            self.ownership.run_id,
            self.ownership.attempt,
        ):
            raise ValueError("Grant does not match the authorized Run attempt")
        until = self.ownership.lease_until
        if (until is None) != (self.lease_seconds is None):
            raise ValueError("Grant duration and lease must be supplied together")
        if (
            until is not None
            and self.run.started_at is not None
            and until <= self.run.started_at
        ):
            raise ValueError("Lease must extend beyond first authorization")
        return self
