"""Direct and scheduled Run admission. The injected executor owns the entire authorized attempt."""

from inspect import getattr_static, iscoroutinefunction
from typing import Self, TypeVar, cast
from uuid import uuid4

from ai_read_harness.checkpoints import RecoveryIncompatible, WorkflowIdentity
from ai_read_harness.contracts import Contract, Identifier
from ai_read_harness.exceptions import ConfigurationError
from ai_read_harness.workflows import (
    RecoverableWorkflow,
    ResumableWorkflow,
    ScheduledWorkflow,
    Workflow,
    WorkflowInputRepository,
    WorkflowInputSnapshot,
    WorkflowOutputSnapshot,
    WorkflowResolver,
)
from ai_read_harness.workflows.inputs import EncodedWorkflowInput

from .exceptions import RunAlreadyExists, RunOwnershipLost, RunResultUnavailable
from .executor import RunExecutor, SavedInput
from .lifecycle import RunStatus
from .models import RunDispatchMode, RunOptions, RunRecord, TimeoutSeconds
from .operations import AcquireRejected
from .policy import RunPolicy, resolve_run_timeout
from .repository import DispatchRepository
from .result import RunCancelled, RunCompleted, RunFailed, RunResult, RunTimedOut

InputT = TypeVar("InputT")
OutputT = TypeVar("OutputT")


def _rejected_result(
    rejection: AcquireRejected,
) -> RunCancelled | RunTimedOut | RunFailed:
    """Creation and first acquisition can race cancellation or another claimant."""
    run = rejection.run
    if not run.status.terminal:
        raise RunOwnershipLost(run.run_id, rejection.reason.value)
    return _terminal_failure(run)


def _terminal_failure(run: RunRecord) -> RunCancelled | RunTimedOut | RunFailed:
    if run.status is RunStatus.CANCELLED:
        return RunCancelled(run_id=run.run_id)
    if run.status is RunStatus.TIMED_OUT:
        return RunTimedOut(run_id=run.run_id)
    if run.status is RunStatus.FAILED and run.failure is not None:
        return RunFailed(run_id=run.run_id, failure=run.failure)
    raise RunResultUnavailable(run.run_id)


class ScheduledSubmission(Contract):
    """Frozen execution intent for durable host handoff. Never expose to clients."""

    run_id: Identifier
    workflow: WorkflowIdentity
    encoded: EncodedWorkflowInput
    output_codec_version: Identifier
    effective_timeout_seconds: TimeoutSeconds | None


class RunService:
    def __init__(
        self,
        *,
        runtime: RunExecutor,
        policy: RunPolicy | None = None,
        registry: WorkflowResolver | None = None,
    ) -> None:
        self._registry = registry
        self._runtime = runtime
        self._policy = policy if policy is not None else RunPolicy()

    @classmethod
    def in_memory(
        cls,
        *,
        policy: RunPolicy | None = None,
        registry: WorkflowResolver | None = None,
    ) -> Self:
        from ai_read_harness.assembly import memory_runtime

        return cls(runtime=memory_runtime(), policy=policy, registry=registry)

    async def run(
        self,
        *,
        workflow: Workflow[InputT, OutputT],
        input: InputT,
        options: RunOptions | None = None,
    ) -> RunResult[OutputT]:
        """Create a new Run and wait for its confirmed result. Never resume by ID."""
        record = await self._create_direct(workflow, input, options)
        return await self._execute(record.run_id, workflow, input)

    def _dispatch_store(self) -> DispatchRepository:
        repository = self._runtime.repository
        if not isinstance(repository, DispatchRepository):
            raise ConfigurationError("Repository lacks dispatch and result storage")
        return repository

    def _resolve(self, identity: WorkflowIdentity) -> ScheduledWorkflow:
        if self._registry is None:
            raise ConfigurationError("Scheduling requires a Workflow registry")
        resolved = self._registry.resolve(identity)
        identity.require_compatible(resolved.identity)
        return resolved

    async def submit(
        self,
        *,
        workflow: ScheduledWorkflow[InputT, OutputT],
        input: InputT,
        options: RunOptions | None = None,
    ) -> RunRecord:
        """Persist only. No grant or Run clock starts until a worker has capacity."""
        submission = self.prepare_submission(
            workflow=workflow, input=input, options=options
        )
        return await self.submit_prepared(submission)

    def prepare_submission(
        self,
        *,
        workflow: ScheduledWorkflow[InputT, OutputT],
        input: InputT,
        options: RunOptions | None = None,
    ) -> ScheduledSubmission:
        self.require_scheduling()
        registered = self._resolve(workflow.identity)
        if not iscoroutinefunction(
            getattr(workflow, "resume", None)
        ) or not iscoroutinefunction(getattr(workflow, "run", None)):
            raise ConfigurationError(
                "Submission requires an explicitly resumable Workflow"
            )
        if any(
            getattr(getattr(workflow, attr, None), "version", None)
            != getattr(registered, attr).version
            for attr in ("input_codec", "output_codec")
        ):
            raise RecoveryIncompatible(
                "Submission codecs differ from registered Workflow"
            )
        request = options if options is not None else RunOptions()
        codec = registered.input_codec
        encoded = EncodedWorkflowInput(
            codec_version=codec.version, payload=codec.encode(input)
        )
        encoded.decode(codec)
        return ScheduledSubmission(
            run_id=request.run_id or str(uuid4()),
            workflow=registered.identity,
            encoded=encoded,
            output_codec_version=registered.output_codec.version,
            effective_timeout_seconds=resolve_run_timeout(self._policy, request),
        )

    async def submit_prepared(self, submission: ScheduledSubmission) -> RunRecord:
        submission = submission.model_copy(deep=True)
        workflow = self._resolve(submission.workflow)
        if workflow.output_codec.version != submission.output_codec_version:
            raise RecoveryIncompatible("Output codec changed")
        submission.encoded.decode(workflow.input_codec)
        resolve_run_timeout(
            self._policy,
            RunOptions(timeout_seconds=submission.effective_timeout_seconds),
        )
        return await self._persist_submission(submission, cancelled=False)

    async def _persist_submission(
        self, submission: ScheduledSubmission, *, cancelled: bool
    ) -> RunRecord:
        return await self._dispatch_store().create_dispatch(
            run_id=submission.run_id,
            workflow=submission.workflow,
            effective_timeout_seconds=submission.effective_timeout_seconds,
            encoded=submission.encoded,
            dispatch_mode=RunDispatchMode.SCHEDULED,
            output_codec_version=submission.output_codec_version,
            cancelled=cancelled,
        )

    async def verify_submission(self, submission: ScheduledSubmission) -> RunRecord:
        """Check immutable admission facts without exposing stored input or acquiring a Run."""
        submission = submission.model_copy(deep=True)
        record = await self.get(submission.run_id)
        if (
            record.dispatch_mode is not RunDispatchMode.SCHEDULED
            or record.workflow != submission.workflow
            or record.effective_timeout_seconds != submission.effective_timeout_seconds
            or record.output_codec_version != submission.output_codec_version
            or await self._dispatch_store().scheduled_input_digest(record.run_id)
            != WorkflowInputSnapshot.create(record, submission.encoded).content_digest
        ):
            raise RecoveryIncompatible("Run belongs to a different submission")
        return record

    async def cancel_submission(self, submission: ScheduledSubmission) -> RunRecord:
        """Fence a delayed insert with the same immutable ID, even if no Run exists yet."""
        submission = submission.model_copy(deep=True)
        try:
            return await self._persist_submission(submission, cancelled=True)
        except RunAlreadyExists:
            record = await self.verify_submission(submission)
            return await self.cancel(record.run_id)

    async def _create_direct(
        self,
        workflow: Workflow[InputT, OutputT],
        input: InputT,
        options: RunOptions | None,
    ) -> RunRecord:
        request = options if options is not None else RunOptions()
        timeout = resolve_run_timeout(self._policy, request)
        run_id = request.run_id if request.run_id is not None else str(uuid4())
        repository = self._runtime.repository
        encoded = None
        missing = object()
        if getattr_static(workflow, "input_codec", missing) is not missing:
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
            encoded.decode(codec)
        if getattr_static(workflow, "output_codec", missing) is not missing:
            output_codec = getattr(workflow, "output_codec")
            if output_codec is None:
                raise ConfigurationError("Missing Workflow output codec")
            return await self._dispatch_store().create_dispatch(
                run_id=run_id,
                workflow=workflow.identity,
                effective_timeout_seconds=timeout,
                encoded=encoded,
                dispatch_mode=RunDispatchMode.DIRECT,
                output_codec_version=output_codec.version,
            )
        if encoded is not None:
            return await repository.create_with_input(
                run_id=run_id,
                workflow=workflow.identity,
                effective_timeout_seconds=timeout,
                encoded=encoded,
            )
        return await repository.create(
            run_id=run_id, workflow=workflow.identity, effective_timeout_seconds=timeout
        )

    def require_scheduling(self) -> None:
        if self._registry is None or not isinstance(
            self._runtime.repository, WorkflowInputRepository
        ):
            raise ConfigurationError(
                "Scheduling requires a registry and recoverable input storage"
            )
        self._dispatch_store()

    async def scheduled_ids(
        self, *, after: Identifier | None, limit: int
    ) -> tuple[Identifier, ...]:
        if self._registry is None or limit < 1:
            raise ConfigurationError(
                "Discovery requires a registry and positive capacity"
            )
        return await self._dispatch_store().scheduled_ids(after=after, limit=limit)

    async def dispatch_scheduled(self, run_id: Identifier) -> None:
        record = await self.get(run_id)
        if (
            record.dispatch_mode is not RunDispatchMode.SCHEDULED
            or record.status.terminal
        ):
            return
        if record.cancel_requested_at is not None or record.deadline_at is not None:
            if await self._dispatch_store().settle_scheduled(run_id):
                return
        workflow = self._resolve(record.workflow)
        if (
            await self._dispatch_store().scheduled_input_version(run_id)
            != workflow.input_codec.version
        ):
            raise RecoveryIncompatible("Scheduled input codec changed")
        await self.resume(run_id=run_id, workflow=workflow)

    async def get_result(
        self, run_id: Identifier, *, workflow: Workflow[InputT, OutputT] | None = None
    ) -> RunResult[OutputT]:
        """Read confirmed output without granting authority or entering Workflow code."""
        record = await self.get(run_id)
        if workflow is not None:
            record.workflow.require_compatible(workflow.identity)
        if not record.status.terminal:
            raise RunResultUnavailable(run_id)
        if record.status is not RunStatus.COMPLETED:
            return _terminal_failure(record)
        if record.output_codec_version is None:
            raise RunResultUnavailable(run_id)
        resolved = workflow if workflow is not None else self._resolve(record.workflow)
        codec = getattr(resolved, "output_codec", None)
        if codec is None:
            raise RecoveryIncompatible("Missing output codec")
        raw = await self._dispatch_store().load_output(run_id)
        if raw is None:
            raise RunResultUnavailable(run_id)
        output = WorkflowOutputSnapshot.read(raw, run_id=run_id).restore(record, codec)
        return RunCompleted(run_id=run_id, output=output)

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
        if (
            record.output_codec_version is not None
            and getattr(getattr(workflow, "output_codec", None), "version", None)
            != record.output_codec_version
        ):
            raise RecoveryIncompatible("Output codec changed")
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
