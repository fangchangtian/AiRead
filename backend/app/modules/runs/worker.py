from datetime import timedelta
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from ai_read_harness.runtime.runner import RunRunner
from ai_read_harness.scheduler.worker import RunScheduler
from ai_read_harness.scheduler.worker import stop_run_worker as stop_run_worker
from app.modules.runs.execution import Execute, RunAttemptExecutor
from app.modules.runs.repository import AgentRun, RunRepository


class RunWorker(RunScheduler[AgentRun]):
    """Bind the Harness scheduler to the App's store and attempt executor."""

    def __init__(
        self, repository: RunRepository, runner: RunRunner, execute: Execute,
        *, workflow: str, config_version: str, timeout_seconds: float,
        poll_seconds: float = 0.5, lease: timedelta | None = None, heartbeat_seconds: float | None = None,
    ) -> None:
        self._runs = repository
        lease_duration = lease if lease is not None else timedelta(seconds=timeout_seconds + 10)
        executor = RunAttemptExecutor(
            repository, runner, execute,
            timeout_seconds=timeout_seconds, cancel_poll_seconds=poll_seconds,
            lease=lease_duration, heartbeat_seconds=heartbeat_seconds,
        )
        super().__init__(
            repository, executor.run,
            workflow=workflow, config_version=config_version,
            lease=lease_duration,
            poll_seconds=poll_seconds, storage_errors=(SQLAlchemyError,),
        )

    async def run_dispatched(self, dispatch_id: UUID, run_id: UUID) -> bool:
        run = await self._runs.claim(self._workflow, self._config_version, self._lease, dispatch=(dispatch_id, run_id))
        if run is None:
            return False
        await self._run_claimed(run)
        return True
