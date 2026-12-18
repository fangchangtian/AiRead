"""Direct Run admission. The injected executor owns the entire authorized attempt."""

from inspect import getattr_static, iscoroutinefunction
from typing import Self, TypeVar, cast
from uuid import uuid4

from ai_read_harness.checkpoints import RecoveryIncompatible
from ai_read_harness.contracts import Identifier
from ai_read_harness.exceptions import ConfigurationError
from ai_read_harness.workflows import (
    RecoverableWorkflow,
    ResumableWorkflow,
    Workflow,
    WorkflowInputRepository,
)
from ai_read_harness.workflows.inputs import EncodedWorkflowInput

from .exceptions import RunOwnershipLost, RunResultUnavailable
from .executor import RunExecutor, SavedInput
from .lifecycle import RunStatus
from .models import RunOptions, RunRecord
from .operations import AcquireRejected
from .policy import RunPolicy, resolve_run_timeout
from .result import RunCancelled, RunFailed, RunResult, RunTimedOut

InputT = TypeVar("InputT")
OutputT = TypeVar("OutputT")


def _rejected_result(
    rejection: AcquireRejected,
) -> RunCancelled | RunTimedOut | RunFailed:
    """Creation and first acquisition can race cancellation or another claimant."""
    run = rejection.run
    if run.status is RunStatus.CANCELLED:
        return RunCancelled(run_id=run.run_id)
    if run.status is RunStatus.TIMED_OUT:
        return RunTimedOut(run_id=run.run_id)
    if run.status is RunStatus.FAILED and run.failure is not None:
        return RunFailed(run_id=run.run_id, failure=run.failure)
    if run.status is RunStatus.COMPLETED:
        raise RunResultUnavailable(run.run_id)
    # A rejection alone never authorizes administrative finalization or a retry.
    raise RunOwnershipLost(run.run_id, rejection.reason.value)


class RunService:
    def __init__(
        self, *, runtime: RunExecutor, policy: RunPolicy | None = None
    ) -> None:
        self._runtime = runtime
        self._policy = policy if policy is not None else RunPolicy()

    @classmethod
    def in_memory(cls, *, policy: RunPolicy | None = None) -> Self:
        from ai_read_harness.assembly import memory_runtime

        return cls(runtime=memory_runtime(), policy=policy)

    async def run(
        self,
        *,
        workflow: Workflow[InputT, OutputT],
        input: InputT,
        options: RunOptions | None = None,
    ) -> RunResult[OutputT]:
        """Create a new Run and wait for its confirmed result. Never resume by ID."""
        request = options if options is not None else RunOptions()
        timeout = resolve_run_timeout(self._policy, request)
        run_id = request.run_id if request.run_id is not None else str(uuid4())
        repository = self._runtime.repository
        # Inspect declarations without evaluating properties. A broken codec
        # property must fail admission, even when it raises AttributeError.
        missing = object()
        if getattr_static(workflow, "input_codec", missing) is missing:
            await repository.create(
                run_id=run_id,
                workflow=workflow.identity,
                effective_timeout_seconds=timeout,
            )
        else:
            if not isinstance(repository, WorkflowInputRepository):
                raise ConfigurationError(
                    "Run repository lacks atomic Workflow input storage"
                )
            codec = cast(RecoverableWorkflow[InputT, OutputT], workflow).input_codec
            if codec is None:
                raise ConfigurationError("Missing Workflow input codec")
            encoded = EncodedWorkflowInput(
                codec_version=codec.version, payload=codec.encode(input)
            )
            input = encoded.decode(codec)
            await repository.create_with_input(
                run_id=run_id,
                workflow=workflow.identity,
                effective_timeout_seconds=timeout,
                encoded=encoded,
            )
        return await self._execute(run_id, workflow, input)

    async def resume(
        self,
        *,
        run_id: Identifier,
        workflow: ResumableWorkflow[InputT, OutputT],
    ) -> RunResult[OutputT]:
        """Claim an existing Run using only the original saved input and deadline."""
        repository = self._runtime.repository
        record = await repository.get(run_id)
        record.workflow.require_compatible(workflow.identity)
        if not isinstance(repository, WorkflowInputRepository):
            raise ConfigurationError("Run repository lacks Workflow input storage")
        if (
            getattr_static(workflow, "input_codec", None) is None
            or workflow.input_codec is None
            or not iscoroutinefunction(getattr(workflow, "resume", None))
        ):
            raise RecoveryIncompatible("Explicit async resume and input codec required")
        return await self._execute(run_id, workflow, SavedInput())

    async def _execute(
        self,
        run_id: Identifier,
        workflow: Workflow[InputT, OutputT],
        input: InputT | SavedInput,
    ) -> RunResult[OutputT]:
        claim = await self._runtime.repository.acquire(
            run_id=run_id, lease_seconds=self._policy.lease_seconds
        )
        if isinstance(claim, AcquireRejected):
            return _rejected_result(claim)
        result = await self._runtime.execute(
            attempt=claim, workflow=workflow, input=input
        )
        if result.run_id != run_id:
            raise RunResultUnavailable(run_id)
        return result

    async def get(self, run_id: Identifier) -> RunRecord:
        """Query lifecycle facts. Before creation a caller-supplied ID may still be unknown."""
        return await self._runtime.repository.get(run_id)

    async def cancel(self, run_id: Identifier) -> RunRecord:
        """Request cancellation without waiting for a running attempt to finish."""
        return await self._runtime.repository.request_cancel(run_id)
