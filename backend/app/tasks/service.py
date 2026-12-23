"""User identity is supplied by the authenticated host, never by task input."""

from collections.abc import Mapping

from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.contracts import JSONObject
from ai_read_harness.workflows import WorkflowResolver
from app.shared.exceptions import ApplicationError, DependencyUnavailable

from .contracts import OrderedTask, TaskDefinition
from .models import Task, TaskRequest
from .repository import TaskRepository


class UnknownTaskType(ApplicationError):
    status_code = 422
    code = "UNKNOWN_TASK_TYPE"
    message = "不支持的任务类型"


class TaskNotFound(ApplicationError):
    status_code = 404
    code = "TASK_NOT_FOUND"
    message = "任务不存在"


class TaskService:
    def __init__(
        self,
        *,
        repository: TaskRepository,
        definitions: Mapping[str, TaskDefinition],
        registry: WorkflowResolver,
    ):
        self._repository = repository
        self._definitions = dict(definitions)
        self._identities: dict[str, WorkflowIdentity] = {}
        for task_type, definition in self._definitions.items():
            workflow = definition.workflow
            registered = registry.resolve(workflow.identity)
            if (
                registered.identity != workflow.identity
                or registered.input_codec.version != workflow.input_codec.version
                or registered.output_codec.version != workflow.output_codec.version
            ):
                raise DependencyUnavailable()
            self._identities[task_type] = workflow.identity

    async def accept(
        self, *, user_id: str, task_type: str, idempotency_key: str, input: JSONObject
    ) -> Task:
        request = TaskRequest(
            user_id=user_id,
            task_type=task_type,
            idempotency_key=idempotency_key,
            input=input,
        )
        definition = self._definitions.get(request.task_type)
        if definition is None:
            raise UnknownTaskType()
        # Hooks may inspect mutable nested JSON. Do not let them rewrite the snapshot.
        await definition.authorize(request.model_copy(deep=True))
        return await self._repository.accept(
            request,
            workflow=self._identities[task_type],
            ordering_key=definition.ordering_key(request.model_copy(deep=True))
            if isinstance(definition, OrderedTask)
            else None,
        )

    @property
    def repository(self) -> TaskRepository:
        return self._repository

    async def cancel(self, *, user_id: str, task_id: str) -> Task:
        await self.get(user_id=user_id, task_id=task_id)
        return await self._repository.request_cancel(user_id=user_id, task_id=task_id)

    async def get(self, *, user_id: str, task_id: str) -> Task:
        task = await self._repository.get(user_id=user_id, task_id=task_id)
        if task is None or task.user_id != user_id:
            raise TaskNotFound()
        await self.authorized_definition(task)
        return task

    async def authorized_definition(self, task: Task) -> TaskDefinition:
        definition = self._definitions.get(task.task_type)
        if definition is None:
            raise DependencyUnavailable()
        await definition.authorize(
            TaskRequest.model_validate(
                task.model_dump(include=set(TaskRequest.model_fields))
            )
        )
        return definition
