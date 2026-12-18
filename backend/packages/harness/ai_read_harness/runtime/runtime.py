from typing import TypeVar

from ai_read_harness.run.executor import SavedInput
from ai_read_harness.run.ownership import ClaimedAttempt
from ai_read_harness.run.repository import RunRepository
from ai_read_harness.run.result import RunResult
from ai_read_harness.workflows import Workflow

from .attempt import _AttemptRuntime
from .config import RuntimeConfig

InputT = TypeVar("InputT")
OutputT = TypeVar("OutputT")


class Runtime:
    """Reusable executor. All mutable execution state belongs to one attempt."""

    def __init__(
        self, *, repository: RunRepository, config: RuntimeConfig | None = None
    ) -> None:
        self._repository = repository
        self._issuer = object()
        self._config = config if config is not None else RuntimeConfig()

    @property
    def repository(self) -> RunRepository:
        return self._repository

    async def execute(
        self,
        *,
        attempt: ClaimedAttempt,
        workflow: Workflow[InputT, OutputT],
        input: InputT | SavedInput,
    ) -> RunResult[OutputT]:
        return await _AttemptRuntime(
            self.repository, attempt, self._config, workflow, input, issuer=self._issuer
        ).run()
