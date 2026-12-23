"""Map only confirmed terminal output. The repository commits business writes."""

from ai_read_harness.agent.result import AgentStopped
from ai_read_harness.run.result import RunCompleted, RunResult
from .contracts import TaskDefinition
from .models import DeliveryStatus, Task


class DeliveryRejected(Exception):
    """A permanent business validation failure. Never publish the candidate."""


class AnswerRejected(DeliveryRejected):
    """Invalid generated text, detected before any business publication."""


async def prepare_delivery(
    task: Task, definition: TaskDefinition, result: RunResult
) -> Task:
    if result.run_id != task.run_id:
        raise DeliveryRejected()
    if not isinstance(result, RunCompleted):
        raise DeliveryRejected()
    output = await definition.validate_output(task.model_copy(deep=True), result.output)
    if isinstance(output, AgentStopped):
        return task.model_copy(
            update={"delivery_status": DeliveryStatus.SKIPPED, "stopped": output}
        )
    if not isinstance(output, dict):
        raise DeliveryRejected()
    # The transaction replaces this provisional timestamp with its own clock.
    return Task.model_validate(
        {
            **task.model_dump(),
            "result": output,
            "delivery_status": DeliveryStatus.DELIVERED,
            "delivered_at": task.updated_at,
        }
    )
