"""Business operations supplied by the owning feature via bootstrap."""

from typing import Protocol, TypeVar, runtime_checkable

from ai_read_harness.agent.result import AgentStopped
from ai_read_harness.contracts import JSONObject
from ai_read_harness.workflows import ScheduledWorkflow

from .models import Task, TaskRequest

InputT = TypeVar("InputT")
OutputT = TypeVar("OutputT")


@runtime_checkable
class OrderedTask(Protocol):
    def ordering_key(self, request: TaskRequest) -> str:
        """Stable business stream within a user, such as a reading session."""
        ...


class TaskDefinition(Protocol[InputT, OutputT]):
    @property
    def workflow(self) -> ScheduledWorkflow[InputT, OutputT]: ...

    async def authorize(self, request: TaskRequest) -> None:
        """Reject unauthorized resource access before acceptance or replay."""
        ...

    async def prepare_input(self, task: Task) -> InputT:
        """Resolve history only when eligible. Freeze before the first submit."""
        ...

    async def validate_output(
        self, task: Task, output: OutputT
    ) -> JSONObject | AgentStopped:
        """Recheck access and evidence before the App delivery transaction."""
        ...
