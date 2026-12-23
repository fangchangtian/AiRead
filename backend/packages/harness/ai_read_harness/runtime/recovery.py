"""Opt-in, dispatch-scoped access to recovery data. No graph decisions here."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable
from uuid import UUID

from ai_read_harness.checkpoints import (
    CheckpointCommitRecord,
    CheckpointPayload,
    CheckpointRef,
    CheckpointRepository,
    CheckpointScope,
    CheckpointSnapshot,
    RecoveryResourceMissing,
)
from ai_read_harness.exceptions import ConfigurationError
from ai_read_harness.run.context import RunContext
from ai_read_harness.run.ownership import RunOwnership
from ai_read_harness.workflows import WorkflowContext

from .context import _Dispatch, _resolve_dispatch
from .runtime import Runtime

if TYPE_CHECKING:
    from ai_read_harness.agent.config import AgentConfig
    from ai_read_harness.agent.identity import RecoveryIdentity
    from ai_read_harness.agent.recovery import (
        AgentRecoveryRepository,
        AgentRecoverySnapshot,
    )
    from ai_read_harness.context.recovery import (
        MaterialKey,
        MaterialRecovery,
        MaterialSnapshot,
    )


@runtime_checkable
class _Checkpoints(Protocol):
    def bind_checkpoints(self, ownership: RunOwnership) -> CheckpointRepository: ...


@runtime_checkable
class _Materials(Protocol):
    def bind_material_recovery(
        self, ownership: RunOwnership, *, context: RunContext, agent: bool
    ) -> MaterialRecovery: ...


@runtime_checkable
class _AgentSnapshots(Protocol):
    def bind_agent_recovery(
        self, ownership: RunOwnership
    ) -> AgentRecoveryRepository: ...


@dataclass(frozen=True, slots=True, repr=False)
class ScopedCheckpoints:
    _dispatch: _Dispatch
    _repository: CheckpointRepository
    _scope: CheckpointScope

    async def load(self) -> CheckpointSnapshot | None:
        self._dispatch.check_active()
        result = await self._repository.load(self._scope)
        self._dispatch.check_active()
        return result

    async def commit(
        self,
        *,
        commit_id: UUID,
        expected_revision: int | None,
        payload: CheckpointPayload,
    ) -> CheckpointRef:
        self._dispatch.check_active()
        result = await self._repository.commit(
            self._scope,
            commit_id=commit_id,
            expected_revision=expected_revision,
            payload=payload,
        )
        self._dispatch.check_active()
        return result

    async def get_commit(self, *, commit_id: UUID) -> CheckpointCommitRecord | None:
        self._dispatch.check_active()
        result = await self._repository.get_commit(self._scope, commit_id=commit_id)
        self._dispatch.check_active()
        return result


@dataclass(frozen=True, slots=True, repr=False)
class _ScopedMaterials:
    _dispatch: _Dispatch
    _repository: MaterialRecovery

    @property
    def context(self) -> RunContext:
        return self._dispatch.context.run_context

    async def load(self, key: MaterialKey) -> MaterialSnapshot | None:
        self._dispatch.check_active()
        result = await self._repository.load(key)
        self._dispatch.check_active()
        return result

    async def commit(self, snapshot: MaterialSnapshot) -> MaterialSnapshot:
        self._dispatch.check_active()
        result = await self._repository.commit(snapshot)
        self._dispatch.check_active()
        return result


@dataclass(frozen=True, slots=True, repr=False)
class AgentRecovery:
    snapshot: AgentRecoverySnapshot
    checkpoints: ScopedCheckpoints
    materials: MaterialRecovery
    had_snapshot: bool


class RecoveryFactory:
    """One trusted host factory per Runtime. Never pass ownership to a Workflow."""

    def __init__(self, *, runtime: Runtime):
        self._issuer = runtime._issuer

    async def _current(self, context: WorkflowContext) -> _Dispatch:
        dispatch = _resolve_dispatch(self._issuer, context)
        await dispatch.require_current().ensure_active()
        dispatch.check_active()
        return dispatch

    async def workflow_checkpoints(
        self, *, context: WorkflowContext
    ) -> ScopedCheckpoints:
        dispatch = await self._current(context)
        control = dispatch.require_current()
        if not dispatch.input_restored:
            raise RecoveryResourceMissing("Workflow checkpoints require a saved input")
        if not isinstance(control.repository, _Checkpoints):
            raise ConfigurationError("Missing checkpoint storage")
        return ScopedCheckpoints(
            dispatch,
            control.repository.bind_checkpoints(control.owner),
            CheckpointScope.WORKFLOW,
        )

    async def standalone_materials(
        self, *, context: WorkflowContext
    ) -> MaterialRecovery:
        """For independent Context collection outside an Agent."""
        dispatch = await self._current(context)
        control = dispatch.require_current()
        if not isinstance(control.repository, _Materials):
            raise ConfigurationError("Missing material storage")
        return _ScopedMaterials(
            dispatch,
            control.repository.bind_material_recovery(
                control.owner, context=context.run_context, agent=False
            ),
        )

    async def record_before_agent(
        self,
        *,
        context: WorkflowContext,
        position: CheckpointRef,
        identity: RecoveryIdentity,
    ) -> None:
        """Attest the current Workflow position precedes the first Agent entry."""
        dispatch = await self._current(context)
        control = dispatch.require_current()
        if not dispatch.input_restored:
            raise RecoveryResourceMissing("Agent entry requires saved Workflow input")
        if not isinstance(control.repository, _AgentSnapshots):
            raise ConfigurationError("Missing Agent recovery storage")
        snapshots = control.repository.bind_agent_recovery(control.owner)
        await snapshots.record_before_entry(position=position, identity=identity)
        dispatch.check_active()

    async def prepare_agent(
        self,
        *,
        context: WorkflowContext,
        config: AgentConfig,
        identity: RecoveryIdentity,
    ) -> AgentRecovery:
        """The host supplies a freshly authorized identity before entering the graph."""
        dispatch = await self._current(context)
        control = dispatch.require_current()
        repo = control.repository
        if (
            not isinstance(repo, _AgentSnapshots)
            or not isinstance(repo, _Checkpoints)
            or not isinstance(repo, _Materials)
        ):
            raise ConfigurationError("Missing Agent recovery storage")
        snapshots = repo.bind_agent_recovery(control.owner)
        saved = await snapshots.load()
        dispatch.check_active()
        # Storage checks and consumes any first-entry evidence under the Run lock.
        if saved is not None:
            saved.require_compatible(identity)
        elif control.owner.attempt > 1 and (
            not dispatch.input_restored
            or not callable(getattr(snapshots, "record_before_entry", None))
        ):
            raise RecoveryResourceMissing("Missing verified Agent entry support")
        # Idempotent commit also checks config against the freshly supplied identity.
        confirmed = await snapshots.commit(config=config, identity=identity)
        dispatch.check_active()
        confirmed.require_compatible(identity)
        return AgentRecovery(
            confirmed,
            ScopedCheckpoints(
                dispatch, repo.bind_checkpoints(control.owner), CheckpointScope.AGENT
            ),
            _ScopedMaterials(
                dispatch,
                repo.bind_material_recovery(
                    control.owner, context=context.run_context, agent=True
                ),
            ),
            had_snapshot=saved is not None,
        )
