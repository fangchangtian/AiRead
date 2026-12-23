"""Logical calls and individual attempts. All transitions are pure, with no I/O."""

from datetime import datetime, timezone
from enum import StrEnum
from typing import Annotated, Self
from uuid import UUID, uuid4

from pydantic import (
    AfterValidator,
    AwareDatetime,
    Field,
    JsonValue,
    PositiveInt,
    model_validator,
)

from ai_read_harness.contracts import Contract, Identifier, JSONObject, NonnegativeInt, canonical_json
from ai_read_harness.run.exceptions import RunOwnershipLost
from ai_read_harness.tools.contracts import ToolCall, ToolResult
from ai_read_harness.tools.identity import tool_execution_id
from ai_read_harness.tools.policies import RetryPolicy


class ToolExecutionStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    RETRYING = "retrying"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNKNOWN = "unknown"
    CANCELLED = "cancelled"


class ToolAttemptStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    UNKNOWN = "unknown"
    CANCELLED = "cancelled"


UtcTime = Annotated[AwareDatetime, AfterValidator(lambda value: value.astimezone(timezone.utc))]
_TERMINAL = (ToolExecutionStatus.SUCCEEDED, ToolExecutionStatus.FAILED, ToolExecutionStatus.CANCELLED)
_UNCERTAIN = (ToolAttemptStatus.UNKNOWN, ToolAttemptStatus.TIMED_OUT)


class ToolExecutionIntent(Contract):
    """Caller supplies identity and effective arguments. Storage assigns IDs and times."""

    run_id: Identifier
    call_id: Annotated[Identifier, Field(max_length=128)]
    decision_id: Identifier | None = None
    step: PositiveInt | None = None
    index: NonnegativeInt | None = None
    tool_name: Annotated[Identifier, Field(max_length=64)]
    arguments: JSONObject
    idempotency_key: Identifier
    retry_policy: RetryPolicy = RetryPolicy.NEVER


class ToolExecutionRecord(ToolExecutionIntent):
    execution_id: UUID = Field(default_factory=uuid4)
    status: ToolExecutionStatus = ToolExecutionStatus.PENDING
    result: JsonValue = None
    error_code: Identifier | None = None
    created_at: UtcTime
    completed_at: UtcTime | None = None

    @model_validator(mode="after")
    def check_record(self) -> Self:
        if any(x is not None for x in (self.decision_id, self.step, self.index)):
            if self.decision_id is None or self.step is None or self.index is None:
                raise ValueError("Agent calls require decision_id, step and index together")
            if self.call_id != tool_execution_id(self.run_id, self.step, self.index):
                raise ValueError("Agent call ID does not match Run and position")
        if (self.status in _TERMINAL) != (self.completed_at is not None):
            raise ValueError("Only terminal calls require a completion time")
        if self.completed_at is not None and self.completed_at < self.created_at:
            raise ValueError("Completion precedes registration")
        if (self.status is ToolExecutionStatus.FAILED) != (self.error_code is not None):
            raise ValueError("Only final failures require an error code")
        if self.status is not ToolExecutionStatus.SUCCEEDED and self.result is not None:
            raise ValueError("Only success carries output")
        if self.status is ToolExecutionStatus.RETRYING and self.retry_policy is RetryPolicy.NEVER:
            raise ValueError("Retry forbidden")
        return self

    def same_intent(self, other: ToolExecutionIntent) -> bool:
        # Compare canonical JSON so false and 0 do not authorize reuse of each other.
        fields = {"run_id", "call_id", "decision_id", "step", "index", "tool_name",
                  "arguments", "idempotency_key", "retry_policy"}
        return canonical_json(self.model_dump(mode="json", include=fields)) == canonical_json(
            other.model_dump(mode="json", include=fields)
        )

    def to_tool_result(self) -> ToolResult:
        """Return a detached business result. Apply the tool view before exposing it to the model."""
        if self.status not in (ToolExecutionStatus.SUCCEEDED, ToolExecutionStatus.FAILED):
            raise ValueError("No confirmed result to reuse")
        call = ToolCall(call_id=self.call_id, name=self.tool_name, arguments=self.arguments,
                        retry_safe=self.retry_policy is RetryPolicy.SAFE)
        return ToolResult(call=call, output=self.result, error_code=self.error_code).model_copy(deep=True)


class ToolExecutionAttempt(Contract):
    attempt_id: UUID = Field(default_factory=uuid4)
    execution_id: UUID
    run_attempt: PositiveInt
    attempt_no: PositiveInt
    status: ToolAttemptStatus = ToolAttemptStatus.RUNNING
    error_code: Identifier | None = None
    # Only pre-sanitized diagnostics may be supplied. Never pass raw exception text.
    error_message: str | None = Field(default=None, min_length=1, max_length=512)
    started_at: UtcTime
    finished_at: UtcTime | None = None

    @model_validator(mode="after")
    def check_attempt(self) -> Self:
        if self.status is not ToolAttemptStatus.UNKNOWN:
            if (self.status is ToolAttemptStatus.RUNNING) != (self.finished_at is None):
                raise ValueError("Invalid attempt finish time")
        if self.finished_at is not None and self.finished_at < self.started_at:
            raise ValueError("Finish precedes start")
        if self.status in (ToolAttemptStatus.RUNNING, ToolAttemptStatus.SUCCEEDED):
            if self.error_code is not None or self.error_message is not None:
                raise ValueError("Active or successful attempts cannot carry errors")
        if self.status in (ToolAttemptStatus.FAILED, ToolAttemptStatus.TIMED_OUT) and not self.error_code:
            raise ValueError("Failed or timed out attempts require an error code")
        return self


class ToolExecution(Contract):
    """One record plus its latest attempt, not a third table. Keep older attempts in storage."""

    record: ToolExecutionRecord
    latest: ToolExecutionAttempt | None = None

    @model_validator(mode="after")
    def check_pair(self) -> Self:
        record, attempt = self.record, self.latest
        if attempt is None:
            if record.status not in (ToolExecutionStatus.PENDING, ToolExecutionStatus.CANCELLED):
                raise ValueError("Missing latest attempt")
            return self
        if attempt.execution_id != record.execution_id or attempt.started_at < record.created_at:
            raise ValueError("Attempt does not belong to this call")
        if record.completed_at is not None and record.completed_at < (attempt.finished_at or attempt.started_at):
            raise ValueError("Call completed before its attempt")
        allowed = {
            ToolExecutionStatus.PENDING: (),
            ToolExecutionStatus.RUNNING: (ToolAttemptStatus.RUNNING,),
            ToolExecutionStatus.RETRYING: (ToolAttemptStatus.FAILED, *_UNCERTAIN),
            ToolExecutionStatus.UNKNOWN: _UNCERTAIN,
            ToolExecutionStatus.SUCCEEDED: (ToolAttemptStatus.SUCCEEDED, *_UNCERTAIN),
            ToolExecutionStatus.FAILED: (ToolAttemptStatus.FAILED, *_UNCERTAIN),
            ToolExecutionStatus.CANCELLED: (ToolAttemptStatus.CANCELLED, ToolAttemptStatus.FAILED, *_UNCERTAIN),
        }
        if attempt.status not in allowed[record.status]:
            raise ValueError("Inconsistent call and attempt status")
        if attempt.status is ToolAttemptStatus.FAILED and record.status is ToolExecutionStatus.FAILED:
            if record.error_code != attempt.error_code:
                raise ValueError("Final failure differs from attempt")
        return self

    def _update(self, latest: ToolExecutionAttempt | None, **changes) -> Self:
        record = ToolExecutionRecord.model_validate(self.record.model_dump() | changes)
        return type(self)(record=record, latest=latest)

    def start(self, *, run_attempt: int, at: datetime) -> Self:
        if self.record.status not in (ToolExecutionStatus.PENDING, ToolExecutionStatus.RETRYING):
            raise ValueError("Call is not claimable")
        previous = self.latest
        attempt = ToolExecutionAttempt(
            execution_id=self.record.execution_id, run_attempt=run_attempt, started_at=at,
            attempt_no=previous.attempt_no + 1 if previous else 1,
        )
        if previous and (attempt.run_attempt < previous.run_attempt or
                         attempt.started_at < (previous.finished_at or previous.started_at)):
            raise ValueError("Stale Run attempt or start time")
        return self._update(attempt, status=ToolExecutionStatus.RUNNING)

    def cancel_waiting(self, *, at: datetime) -> Self:
        if self.record.status not in (ToolExecutionStatus.PENDING, ToolExecutionStatus.RETRYING):
            raise ValueError("Cannot cancel an unresolved operation")
        return self._update(self.latest, status=ToolExecutionStatus.CANCELLED, completed_at=at)

    def mark_lost(self, *, successor_run_attempt: int) -> Self:
        """After ownership transfer, retain the old owner and leave its finish time unknown."""
        previous = self.latest
        if (previous is None or type(successor_run_attempt) is not int
                or successor_run_attempt <= previous.run_attempt):
            raise ValueError("A newer Run owner is required")
        return self.settle(attempt_id=previous.attempt_id, run_attempt=previous.run_attempt,
                           status=ToolAttemptStatus.UNKNOWN, at=None, error_code=RunOwnershipLost.code)

    def settle(self, *, attempt_id: UUID, run_attempt: int, status: ToolAttemptStatus,
               at: datetime | None, result: JsonValue = None, error_code: str | None = None,
               error_message: str | None = None, retry: bool = False,
               verified_not_applied: bool = False) -> Self:
        """Settle the active attempt. Storage must additionally verify current Run ownership and any required lease."""
        active = self.latest
        if (self.record.status is not ToolExecutionStatus.RUNNING or active is None or type(run_attempt) is not int
                or active.attempt_id != attempt_id or active.run_attempt != run_attempt):
            raise ValueError("Stale or inactive attempt")
        if not isinstance(status, ToolAttemptStatus) or status is ToolAttemptStatus.RUNNING:
            raise ValueError("Missing attempt outcome")
        if type(retry) is not bool:
            raise ValueError("Expected a boolean retry decision")
        finished = ToolExecutionAttempt.model_validate(active.model_dump() | {
            "status": status, "finished_at": at, "error_code": error_code, "error_message": error_message,
        })
        if retry:
            if status is not ToolAttemptStatus.FAILED or not self.record.retry_policy.permits_retry(
                verified_not_applied=verified_not_applied
            ):
                raise ValueError("Retry requires a known failure and permission")
            outcome = ToolExecutionStatus.RETRYING
        elif status in _UNCERTAIN:
            outcome = ToolExecutionStatus.UNKNOWN
        else:
            outcome = ToolExecutionStatus(status.value)
        return self._update(finished, status=outcome, completed_at=at if outcome in _TERMINAL else None,
                            result=result, error_code=error_code if outcome is ToolExecutionStatus.FAILED else None)

    def reconcile(self, *, attempt_id: UUID, outcome: ToolExecutionStatus, at: datetime,
                  result: JsonValue = None, error_code: str | None = None,
                  verified_not_applied: bool = False) -> Self:
        """Record verified business evidence without rewriting the historical timeout/loss."""
        if (self.record.status is not ToolExecutionStatus.UNKNOWN or self.latest is None
                or self.latest.attempt_id != attempt_id):
            raise ValueError("Expected the current unknown attempt")
        if not isinstance(outcome, ToolExecutionStatus):
            raise ValueError("Expected a tool execution status")
        if outcome is ToolExecutionStatus.RETRYING:
            if not self.record.retry_policy.permits_retry(verified_not_applied=verified_not_applied):
                raise ValueError("Unsafe retry")
        elif outcome not in (ToolExecutionStatus.SUCCEEDED, ToolExecutionStatus.FAILED):
            raise ValueError("Expected confirmed outcome or authorized retry")
        return self._update(self.latest, status=outcome, result=result, error_code=error_code,
                            completed_at=at if outcome in _TERMINAL else None)
