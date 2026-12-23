import asyncio
from time import perf_counter
from typing import TypeVar

from ai_read_harness.observability.observer import Observer, attempt_scope, emit
from ai_read_harness.run.exceptions import RunOwnershipLost, RunRepositoryUnavailable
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
        self,
        *,
        repository: RunRepository,
        config: RuntimeConfig | None = None,
        observers: tuple[Observer, ...] = (),
    ) -> None:
        self._repository = repository
        self._observers = tuple(observers)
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
        execution = _AttemptRuntime(
            self.repository, attempt, self._config, workflow, input, issuer=self._issuer
        )
        owner = attempt.ownership
        with attempt_scope(owner.run_id, owner.attempt, self._observers):
            started = perf_counter()
            emit("attempt_started")
            outcome = "failed"
            try:
                result = await execution.run()
                outcome = result.status.value
                return result
            except asyncio.CancelledError:
                outcome = "interrupted"
                raise
            except RunOwnershipLost:
                outcome = "ownership_lost"
                raise
            except RunRepositoryUnavailable:
                outcome = "unconfirmed"
                raise
            finally:
                emit("attempt_finished", outcome=outcome, started=started)
