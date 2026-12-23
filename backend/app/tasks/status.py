"""Project verified App and Harness snapshots without persisting execution state."""

from ai_read_harness.exceptions import HarnessError
from ai_read_harness.run.service import RunService
from app.shared.exceptions import DependencyUnavailable

from ai_read_harness.run.lifecycle import RunStatus
from ai_read_harness.run.models import RunDispatchMode, RunRecord

from .models import DeliveryStatus, SubmissionStatus, Task


from .schemas import StopDetails, StopUsage, TaskSnapshot, TaskStatus


def task_status(task: Task, run: RunRecord | None = None) -> TaskStatus:
    """Only pass a Run after submission intent has been verified."""
    cancelling = task.cancel_requested_at is not None
    if task.submission_status is not SubmissionStatus.SUBMITTED:
        if run is not None:
            raise ValueError("Unverified Run")
        if task.submission_status is SubmissionStatus.CANCELLED:
            return TaskStatus.CANCELLED
        if task.submission_status is SubmissionStatus.BLOCKED:
            return TaskStatus.FAILED
        return TaskStatus.CANCELLING if cancelling else TaskStatus.QUEUED

    if (
        run is None
        or run.run_id != task.run_id
        or run.workflow != task.workflow_identity
        or run.dispatch_mode is not RunDispatchMode.SCHEDULED
    ):
        raise ValueError("Missing or mismatched scheduled Run")

    delivery = task.delivery_status
    if run.status is RunStatus.COMPLETED:
        if delivery is DeliveryStatus.DELIVERED:
            return TaskStatus.SUCCEEDED
        if delivery is DeliveryStatus.BLOCKED:
            return TaskStatus.FAILED
        if task.stopped is not None:
            return TaskStatus.STOPPED
        if delivery is DeliveryStatus.SKIPPED:
            raise ValueError("Missing stop details")
        return TaskStatus.FINALIZING

    if task.stopped is not None or delivery is DeliveryStatus.DELIVERED:
        raise ValueError("Business output requires a completed Run")
    if delivery is DeliveryStatus.BLOCKED:
        return TaskStatus.FAILED
    if run.status.terminal:
        return TaskStatus(run.status.value)
    if delivery is not DeliveryStatus.PENDING:
        raise ValueError("Active Run requires pending delivery")
    if cancelling or run.cancel_requested_at is not None:
        return TaskStatus.CANCELLING
    return TaskStatus(run.status.value)


async def public_snapshot(task: Task, runs: RunService) -> TaskSnapshot:
    run = None
    if task.delivery_status is DeliveryStatus.BLOCKED:
        status = TaskStatus.FAILED
    else:
        try:
            if task.submission_status is SubmissionStatus.SUBMITTED:
                intent = task.submission()
                if intent is None:
                    raise DependencyUnavailable()
                run = await runs.verify_submission(intent)
            status = task_status(task, run)
        except (HarnessError, ValueError):
            raise DependencyUnavailable() from None
    stopped = None
    if task.stopped and status is TaskStatus.STOPPED:
        usage = task.stopped.usage
        stopped = StopDetails(
            reason=task.stopped.reason.value,
            usage=StopUsage(**usage.model_dump(), total_tokens=usage.total_tokens),
        )
    book_error = None
    if task.task_type == "books.ingest" and run and run.failure and run.failure.code in (
        "BOOK_PARSER_UNAVAILABLE", "BOOK_PARSE_FAILED", "BOOK_OCR_REQUIRED", "BOOK_PARSE_TIMEOUT",
    ):
        book_error = run.failure.code
    return TaskSnapshot(
        can_recheck=task.can_recheck,
        task_id=task.task_id,
        task_type=task.task_type,
        created_at=task.created_at,
        status=status,
        result=task.result if status is TaskStatus.SUCCEEDED else None,
        stopped=stopped,
        error_code=(
            task.error_code
            if task.error_code
            in (
                "TASK_ACCESS_OR_INPUT_REJECTED",
                "TASK_VERIFICATION_FAILED",
                "TASK_ANSWER_REJECTED",
            )
            else book_error or "TASK_FAILED"
        )
        if status is TaskStatus.FAILED
        else None,
    )
