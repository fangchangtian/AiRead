"""Internal snapshots. Never serialize a Task directly into a user response."""

from enum import StrEnum
from hashlib import sha256
from typing import Annotated, Self

from pydantic import AwareDatetime, Field, model_validator

from ai_read_harness.agent.result import AgentStopped
from ai_read_harness.run.service import ScheduledSubmission
from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.contracts import Contract, Identifier, JSONObject, canonical_json


class SubmissionStatus(StrEnum):
    PENDING = "pending"
    SUBMITTED = "submitted"
    CANCELLED = "cancelled"
    BLOCKED = "blocked"


class DeliveryStatus(StrEnum):
    PENDING = "pending"
    DELIVERED = "delivered"
    SKIPPED = "skipped"
    BLOCKED = "blocked"


class TaskRequest(Contract):
    user_id: Identifier
    task_type: Identifier
    idempotency_key: Annotated[str, Field(pattern=r"^[!-~]{1,128}$")]
    input: JSONObject

    def digest(self) -> str:
        data = canonical_json({"task_type": self.task_type, "input": self.input})
        return sha256(data.encode("utf-8")).hexdigest()


class Task(TaskRequest):
    task_id: Identifier
    run_id: Identifier
    workflow_identity: WorkflowIdentity
    input_digest: str
    created_at: AwareDatetime
    updated_at: AwareDatetime
    submission_status: SubmissionStatus = SubmissionStatus.PENDING
    delivery_status: DeliveryStatus = DeliveryStatus.PENDING
    cancel_requested_at: AwareDatetime | None = None
    delivered_at: AwareDatetime | None = None
    result: JSONObject | None = None
    stopped: AgentStopped | None = None
    error_code: Identifier | None = None
    ordering_key: Identifier | None = None
    queue_position: int | None = None
    submission_json: str | None = None
    submission_digest: str | None = None

    def handoff_digest(self, raw: str) -> str:
        binding = canonical_json(
            [self.task_id, self.user_id, self.run_id, self.input_digest, raw]
        )
        return sha256(binding.encode()).hexdigest()

    def submission(self) -> ScheduledSubmission | None:
        if self.submission_json is None:
            if self.submission_digest is not None:
                raise ValueError("Missing handoff")
            return None
        if self.handoff_digest(self.submission_json) != self.submission_digest:
            raise ValueError("Corrupt handoff")
        intent = ScheduledSubmission.model_validate_json(self.submission_json)
        if intent.run_id != self.run_id or intent.workflow != self.workflow_identity:
            raise ValueError("Handoff identity mismatch")
        return intent

    @model_validator(mode="after")
    def validate_snapshot(self) -> Self:
        if self.task_id == self.run_id or self.input_digest != self.digest():
            raise ValueError("Invalid task identity or input digest")
        for stamp in (self.updated_at, self.cancel_requested_at, self.delivered_at):
            if stamp is not None and not self.created_at <= stamp <= self.updated_at:
                raise ValueError("Invalid task timestamps")
        submission, delivery = self.submission_status, self.delivery_status
        if submission is SubmissionStatus.CANCELLED:
            if (
                self.cancel_requested_at is None
                or delivery is not DeliveryStatus.SKIPPED
            ):
                raise ValueError(
                    "Local cancellation requires intent and skipped delivery"
                )
        elif (
            submission is not SubmissionStatus.SUBMITTED
            and delivery is not DeliveryStatus.PENDING
        ):
            raise ValueError("Delivery requires verified submission")
        delivered = delivery is DeliveryStatus.DELIVERED
        if delivered != (self.result is not None) or delivered != (
            self.delivered_at is not None
        ):
            raise ValueError("Delivered result and timestamp must agree")
        if self.stopped is not None and (
            submission is not SubmissionStatus.SUBMITTED
            or delivery is not DeliveryStatus.SKIPPED
        ):
            raise ValueError("Stopped Agent cannot deliver a normal result")
        blocked = (
            submission is SubmissionStatus.BLOCKED or delivery is DeliveryStatus.BLOCKED
        )
        if blocked != (self.error_code is not None):
            raise ValueError("Blocked tasks require an error code")
        return self

    @property
    def can_recheck(self) -> bool:
        return (
            self.task_type == "reading.ask"
            and self.submission_status is SubmissionStatus.SUBMITTED
            and self.delivery_status is DeliveryStatus.BLOCKED
            and self.error_code == "TASK_VERIFICATION_FAILED"
            and self.cancel_requested_at is None
        )

    def matches(self, request: TaskRequest) -> bool:
        return (
            self.user_id == request.user_id
            and self.idempotency_key == request.idempotency_key
            and self.input_digest == self.digest() == request.digest()
        )
