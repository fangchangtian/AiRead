"""Recoverable App handoff and delivery. Execution and leases stay in Harness."""

import logging

from ai_read_harness.checkpoints import (
    InvalidCheckpoint,
    RecoveryIncompatible,
    RecoveryResourceMissing,
)
from ai_read_harness.run.exceptions import (
    RunAlreadyExists,
    RunNotFound,
    RunResultUnavailable,
    RunPolicyViolation,
)
from ai_read_harness.run.models import RunOptions
from ai_read_harness.run.lifecycle import RunStatus
from ai_read_harness.run.service import RunService
from app.shared.exceptions import ApplicationError

from .delivery import AnswerRejected, DeliveryRejected, prepare_delivery
from .models import DeliveryStatus, SubmissionStatus, Task
from .service import TaskService

logger = logging.getLogger(__name__)


class TaskDispatcher:
    def __init__(self, *, tasks: TaskService, runs: RunService):
        runs.require_scheduling()
        self.tasks = tasks
        self.runs = runs
        self._after = 0

    async def poll(self, *, limit: int = 32) -> int:
        """Process a bounded page. The host controls the polling interval and shutdown."""
        if limit < 1:
            raise ValueError("Expected positive page size")
        page = await self.tasks.repository.pending(after=self._after, limit=limit)
        advanced = 0
        for position, user_id, task_id in page:
            try:
                task = await self.tasks.repository.get(user_id=user_id, task_id=task_id)
                if (
                    task
                    and task.queue_position == position
                    and await self._advance(task)
                ):
                    advanced += 1
            except Exception as exc:
                # A transient fault must not block other streams. Never log payloads.
                logger.warning("Task %s deferred (%s)", task_id, type(exc).__name__)
            self._after = position
        if len(page) < limit:
            self._after = 0
        return advanced

    async def _advance(self, task: Task) -> bool:
        if (
            task.delivery_status is not DeliveryStatus.PENDING
            or task.submission_status
            not in (SubmissionStatus.PENDING, SubmissionStatus.SUBMITTED)
        ):
            return False
        try:
            updated = await self._next(task)
            if updated is None:
                return False
            # A business writer may reject publication after the last access check.
            # Its transaction rolls back before we CAS the original Task to blocked.
            return await self.tasks.repository.advance(task, updated)
        except ApplicationError as exc:
            if exc.status_code not in (401, 403, 404, 422):
                raise
            updated = self._blocked(task, "TASK_ACCESS_OR_INPUT_REJECTED")
        except (
            InvalidCheckpoint,
            RecoveryIncompatible,
            RecoveryResourceMissing,
            DeliveryRejected,
            RunPolicyViolation,
            RunResultUnavailable,
        ):
            updated = self._blocked(task, "TASK_VERIFICATION_FAILED")
        return await self.tasks.repository.advance(task, updated)

    @staticmethod
    def _blocked(task: Task, code: str) -> Task:
        update = {"error_code": code}
        if task.submission_status is SubmissionStatus.SUBMITTED:
            update["delivery_status"] = DeliveryStatus.BLOCKED
        else:
            update["submission_status"] = SubmissionStatus.BLOCKED
        return task.model_copy(update=update)

    async def _next(self, task: Task) -> Task | None:
        try:
            prepared = task.submission()
        except ValueError:
            return self._blocked(task, "TASK_HANDOFF_CORRUPT")
        pending = task.submission_status is SubmissionStatus.PENDING
        if prepared is None:
            if not pending or task.cancel_requested_at is not None:
                raise RecoveryIncompatible("Missing admission intent")
            definition = await self.tasks.authorized_definition(task)
            task.workflow_identity.require_compatible(definition.workflow.identity)
            value = await definition.prepare_input(task.model_copy(deep=True))
            prepared = self.runs.prepare_submission(
                workflow=definition.workflow,
                input=value,
                options=RunOptions(run_id=task.run_id),
            )
            raw = prepared.model_dump_json()
            return task.model_copy(
                update={
                    "submission_json": raw,
                    "submission_digest": task.handoff_digest(raw),
                }
            )

        if task.cancel_requested_at is not None and pending:
            record = await self.runs.cancel_submission(prepared)
        else:
            try:
                record = await self.runs.verify_submission(prepared)
            except RunNotFound:
                if not pending:
                    # Never recreate an already acknowledged Run after storage loss.
                    return self._blocked(task, "TASK_RUN_MISSING")
                definition = await self.tasks.authorized_definition(task)
                task.workflow_identity.require_compatible(definition.workflow.identity)
                try:
                    record = await self.runs.submit_prepared(prepared)
                except RunAlreadyExists:
                    record = await self.runs.verify_submission(prepared)
            if task.cancel_requested_at is not None and not record.status.terminal:
                record = await self.runs.cancel(task.run_id)
        if pending:
            return task.model_copy(
                update={"submission_status": SubmissionStatus.SUBMITTED}
            )
        if not record.status.terminal:
            return None
        if record.status is not RunStatus.COMPLETED:
            # No business output to publish. Revocation must not strand a cancelled stream.
            return task.model_copy(update={"delivery_status": DeliveryStatus.SKIPPED})
        definition = await self.tasks.authorized_definition(task)
        task.workflow_identity.require_compatible(definition.workflow.identity)
        result = await self.runs.get_result(task.run_id, workflow=definition.workflow)
        try:
            return await prepare_delivery(task, definition, result)
        except AnswerRejected:
            if task.task_type != "reading.ask":
                raise
            return self._blocked(task, "TASK_ANSWER_REJECTED")
