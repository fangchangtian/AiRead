from typing import Protocol

from ai_read_harness.run.context import RunContext
from ai_read_harness.run.control import ExecutionControl


class WorkflowContext(ExecutionControl, Protocol):
    """Read-only view of the current attempt, without authority to commit Run state."""

    @property
    def run_context(self) -> RunContext: ...
