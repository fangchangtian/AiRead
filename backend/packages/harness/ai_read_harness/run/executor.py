"""Port shared by direct execution and optional dispatch."""

from typing import Protocol, TypeVar

from ai_read_harness.workflows import Workflow

from .ownership import ClaimedAttempt
from .repository import RunRepository
from .result import RunResult

InputT = TypeVar("InputT")
OutputT = TypeVar("OutputT")


class SavedInput:
    """Require a validated input snapshot. Never pass this marker to a Workflow."""


class RunExecutor(Protocol):
    @property
    def repository(self) -> RunRepository:
        """Stable ordinary repository used for both admission and execution."""
        ...

    async def execute(
        self,
        *,
        attempt: ClaimedAttempt,
        workflow: Workflow[InputT, OutputT],
        input: InputT | SavedInput,
    ) -> RunResult[OutputT]:
        """Own the attempt from entry, including cancellation and failure cleanup.

        Resolve SavedInput before dispatch. Only attempt one may call run.
        Verify Workflow identity before dispatch. Return only after authoritative
        confirmation. Propagate control errors when no final result can be delivered.
        """
        ...
