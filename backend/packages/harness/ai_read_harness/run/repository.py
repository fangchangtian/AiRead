"""Run storage ports. Each operation observes one consistent authority snapshot."""

from datetime import timedelta
from typing import Protocol, TypeVar, runtime_checkable

from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.contracts import Identifier

from .attempt import RunAttemptOutcome, RunAttemptRecord
from .models import RunRecord
from .operations import AcquireResult, OwnershipCheck, WorkflowOutcome
from .ownership import ClaimedAttempt, RunOwnership
from .result import RunFailure


@runtime_checkable
class RunChangeNotifier(Protocol):
    """Optional wakeup hint. Start with zero and always recheck authority."""

    async def wait_for_change(self, run_id: Identifier, *, after: int) -> int: ...


class RunRepository(Protocol):
    """Trusted host port. Never expose to a Workflow.

    Use repository time. Unknown IDs raise RunNotFound. Atomically fence every
    protected write against the latest live grant, including its random identity.
    Commit Run, grant and attempt history together. Stale authority raises
    RunOwnershipLost. Storage uncertainty raises RunRepositoryUnavailable.
    """

    async def create(
        self,
        *,
        run_id: Identifier,
        workflow: WorkflowIdentity,
        effective_timeout_seconds: float | None,
    ) -> RunRecord:
        """Insert QUEUED with fixed policy. Reject duplicate IDs with RunAlreadyExists."""
        ...

    async def get(self, run_id: Identifier) -> RunRecord:
        """Return an immutable lifecycle snapshot without business output."""
        ...

    async def acquire(
        self,
        *,
        run_id: Identifier,
        worker_id: Identifier | None = None,
        lease_seconds: float | None = None,
    ) -> AcquireResult:
        """Reject conflicts without issuing an attempt. Record expired ownership loss.

        Issue a fresh identity and increment the generation only on success.
        Start the Run clock once. None selects the store default (no lease in
        memory, finite for persistent stores). Explicit durations are positive and finite.
        """
        ...

    async def check_ownership(self, ownership: RunOwnership) -> OwnershipCheck:
        """Return the latest live grant and authority time, even during cancellation or timeout."""
        ...

    async def renew(
        self, ownership: RunOwnership, *, lease_seconds: float
    ) -> RunOwnership:
        """Extend a live leased grant without shortening it or altering identity or Run deadline."""
        ...

    async def request_cancel(self, run_id: Identifier) -> RunRecord:
        """Preserve terminal records and first cancellation time. Resolve immediately if unowned."""
        ...

    async def release(
        self,
        ownership: RunOwnership,
        *,
        outcome: RunAttemptOutcome = RunAttemptOutcome.RELEASED,
        error_code: Identifier | None = None,
    ) -> RunRecord:
        """End the attempt and revoke the grant. Cancellation or timeout wins over release.

        Accept only RELEASED, EXECUTION_FAILED or TERMINATED. Otherwise keep the Run
        running without a live owner when no terminal condition applies.
        """
        ...

    async def finalize(
        self, ownership: RunOwnership, *, outcome: WorkflowOutcome
    ) -> RunRecord:
        """Resolve against current facts, close the attempt and revoke its grant.

        None requires cancellation or expiration. Never replace a confirmed terminal record.
        """
        ...

    async def finalize_unowned(
        self, run_id: Identifier, *, failure: RunFailure | None = None
    ) -> RunRecord:
        """Management only. Require trusted authority and no live grant atomically.

        Permit cancellation, expiration or permanent failure only. Never invent an attempt.
        """
        ...

    async def list_attempts(self, run_id: Identifier) -> tuple[RunAttemptRecord, ...]:
        """Return history in ascending generation order, empty before first authorization."""
        ...


RunT_co = TypeVar("RunT_co", bound=ClaimedAttempt, covariant=True)


class RunClaimRepository(Protocol[RunT_co]):
    """Existing scheduler-only polling port, independent of direct execution."""

    async def claim(
        self, workflow: str, config_version: str, lease: timedelta
    ) -> RunT_co | None: ...
