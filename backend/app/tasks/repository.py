"""Atomic App acceptance. No Run creation inside the acceptance transaction."""

from typing import Protocol

from ai_read_harness.checkpoints import WorkflowIdentity
from app.shared.exceptions import ApplicationError

from .models import Task, TaskRequest


class TaskConflict(ApplicationError):
    status_code = 409
    code = "TASK_IDEMPOTENCY_CONFLICT"
    message = "该幂等键已用于其他请求"


class TaskRepository(Protocol):
    async def accept(
        self,
        request: TaskRequest,
        *,
        workflow: WorkflowIdentity,
        ordering_key: str | None = None,
    ) -> Task:
        """Commit a new task or return the original matching request, else conflict."""
        ...

    async def get(self, *, user_id: str, task_id: str) -> Task | None: ...

    async def request_cancel(self, *, user_id: str, task_id: str) -> Task: ...

    async def recheck(self, task: Task) -> bool: ...

    async def has_blocker(self, task: Task) -> bool: ...

    async def pending(self, *, after: int, limit: int) -> list[tuple[int, str, str]]:
        """Eligible queue positions, user IDs and task IDs. Recheck before updating."""
        ...

    async def advance(self, previous: Task, updated: Task) -> bool:
        """Compare and commit one transition with any business writes."""
        ...
