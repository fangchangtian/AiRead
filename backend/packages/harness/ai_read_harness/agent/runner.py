"""Workflow-facing LangGraph entry. The host alone issues live Attempt handles."""

import asyncio
from collections.abc import Callable
from time import perf_counter
from dataclasses import dataclass
from typing import NotRequired, Protocol, TypedDict, Unpack

from ai_read_harness.checkpoints import (
    CheckpointConflict,
    CheckpointPayload,
    CheckpointSnapshot,
    InvalidCheckpoint,
    RecoveryIncompatible,
    RecoveryResourceMissing,
)
from ai_read_harness.context.recovery import MaterialRecovery
from ai_read_harness.contracts import JSONObject
from ai_read_harness.exceptions import ConfigurationError, RunControlError
from ai_read_harness.observability.observer import emit
from ai_read_harness.run.context import RunContext
from ai_read_harness.tools import ToolExecutor, ToolView
from ai_read_harness.workflows import WorkflowContext

from .checkpoint import AgentCheckpointer, CheckpointWriter
from .config import AgentConfig
from .dependencies import AgentDependencies
from .execution import AgentExecution
from .graph import AgentRuntimeContext, GraphDefinition, ReadTools
from .identity import PolicyIdentity, RecoveryIdentity, build_input_identity
from .input import AgentInput
from .receipts import restore_requests
from .result import AgentResult, AgentStopped, result_from_state
from .stopping import check_response_usage
from .state import (
    SCHEMA_VERSION,
    AgentState,
    initial_state,
    input_fingerprint,
    restore_state,
)


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class AgentBinding:
    execution: AgentExecution
    materials: MaterialRecovery
    had_snapshot: bool
    head: CheckpointSnapshot | None
    writer: CheckpointWriter
    read_tools: ReadTools


class AgentHost(Protocol):
    async def open_agent(
        self,
        *,
        context: WorkflowContext,
        config: AgentConfig,
        identity: RecoveryIdentity,
    ) -> AgentBinding:
        """Verify identity and first-entry evidence under the current execution right."""
        ...


class _Invocation(TypedDict):
    context: WorkflowContext
    input: AgentInput
    config: AgentConfig
    dependencies: AgentDependencies
    resource_scope: JSONObject
    policies: NotRequired[tuple[PolicyIdentity, ...]]
    on_text: NotRequired[Callable[[str], None] | None]


@dataclass(frozen=True, slots=True, kw_only=True)
class AgentRunner:
    graph: GraphDefinition
    host: AgentHost

    async def run(self, **kwargs: Unpack[_Invocation]) -> AgentResult:
        """Only the first Workflow Attempt may start a new Agent."""
        return await self._execute(resuming=False, **kwargs)

    async def resume(
        self, *, allow_regeneration: bool = False, **kwargs: Unpack[_Invocation]
    ) -> AgentResult:
        """Use only the latest position. Setting allow_regeneration explicitly
        accepts a possible duplicate charge when a model outcome is unknown.
        It does not authorize any tool retry or bypass an invalid position.
        """
        if type(allow_regeneration) is not bool:
            raise ConfigurationError("Expected boolean regeneration consent")
        return await self._execute(
            resuming=True, allow_regeneration=allow_regeneration, **kwargs
        )

    def _prepare(
        self,
        *,
        run: RunContext,
        input: AgentInput,
        config: AgentConfig,
        dependencies: AgentDependencies,
        resource_scope: JSONObject,
        policies: tuple[PolicyIdentity, ...],
    ) -> tuple[ToolView, RecoveryIdentity]:
        view = dependencies.registry.view(run, allowed_names=config.allowed_tools)
        # Keep host policies separate from the ordered checks actually executed.
        marker = "harness.before_model_checks"
        receipt_marker = "harness.request_receipt"
        progress_marker = "harness.progress_policy"
        if any(policy.name in (marker, receipt_marker, progress_marker) for policy in policies):
            raise ConfigurationError("Reserved check policy name")
        if dependencies.progress is not None:
            spec = getattr(dependencies.progress, "identity", None)
            if not isinstance(spec, PolicyIdentity) or not callable(
                getattr(dependencies.progress, "evidence_keys", None)
            ):
                raise ConfigurationError(
                    "ProgressPolicy requires a PolicyIdentity and evidence_keys method"
                )
            policies = (
                *policies,
                PolicyIdentity(
                    name=progress_marker,
                    version="1",
                    configuration={"policy": spec.model_dump(mode="json")},
                ),
            )
        if dependencies.receipts is not None:
            policies = (
                *policies,
                PolicyIdentity(
                    name=receipt_marker,
                    version="1",
                    configuration=dependencies.receipts.identity.model_dump(
                        mode="json"
                    ),
                ),
            )
        if dependencies.checks:
            checks = []
            for check in dependencies.checks:
                spec = getattr(check, "identity", None)
                if not isinstance(spec, PolicyIdentity) or not callable(
                    getattr(check, "check", None)
                ):
                    raise ConfigurationError(
                        "BeforeModelCheck requires a PolicyIdentity and check method"
                    )
                checks.append(spec.model_dump(mode="json"))
            policies = (
                *policies,
                PolicyIdentity(
                    name=marker, version="1", configuration={"checks": checks}
                ),
            )
        identity = build_input_identity(
            config=config,
            input=input,
            view=view,
            context_builder=dependencies.context_builder,
            graph_name=self.graph.identity.name,
            graph_version=self.graph.identity.version,
            behavior=dependencies.model.behavior,
            capabilities=dependencies.model.capabilities(config.model_settings.model),
            resource_scope=resource_scope,
            policies=policies,
        )
        return view, identity

    def recovery_identity(
        self,
        *,
        context: WorkflowContext,
        input: AgentInput,
        config: AgentConfig,
        dependencies: AgentDependencies,
        resource_scope: JSONObject,
        policies: tuple[PolicyIdentity, ...] = (),
    ) -> RecoveryIdentity:
        """For a Workflow recording its position before first Agent entry."""
        _, identity = self._prepare(
            run=context.run_context,
            input=input,
            config=config,
            dependencies=dependencies,
            resource_scope=resource_scope,
            policies=policies,
        )
        return identity

    async def _execute(
        self,
        *,
        resuming: bool,
        allow_regeneration: bool = False,
        **kwargs: Unpack[_Invocation],
    ) -> AgentResult:
        started = perf_counter()
        emit("agent_restoring" if resuming else "agent_started")
        try:
            result = await self._drive(
                resuming=resuming, allow_regeneration=allow_regeneration, **kwargs
            )
        except (asyncio.CancelledError, RunControlError):
            emit("agent_interrupted", started=started)
            raise
        except Exception:
            emit("agent_failed", started=started)
            raise
        stop = result.reason.value if isinstance(result, AgentStopped) else None
        emit(
            "agent_stopped" if stop else "agent_completed",
            started=started,
            stop_reason=stop,
            steps=result.usage.steps,
            reported_tokens=result.usage.reported_tokens,
            unknown_usage_steps=result.usage.unknown_usage_steps,
        )
        return result

    async def _drive(
        self,
        *,
        resuming: bool,
        allow_regeneration: bool = False,
        context: WorkflowContext,
        input: AgentInput,
        config: AgentConfig,
        dependencies: AgentDependencies,
        resource_scope: JSONObject,
        policies: tuple[PolicyIdentity, ...] = (),
        on_text: Callable[[str], None] | None = None,
    ) -> AgentResult:
        await context.ensure_active()
        run = context.run_context
        if resuming != (run.attempt > 1):
            raise RecoveryIncompatible("Agent entry does not match Workflow Attempt")
        input = input.model_copy(deep=True)
        view, identity = self._prepare(
            run=run,
            input=input,
            config=config,
            dependencies=dependencies,
            resource_scope=resource_scope,
            policies=policies,
        )
        bound = await self.host.open_agent(
            context=context, config=config, identity=identity
        )
        if bound.execution.context is not run or bound.materials.context is not run:
            raise RecoveryIncompatible("Agent resources belong to another Attempt")
        await bound.execution.ensure_active()
        if bound.had_snapshot and not resuming:
            raise CheckpointConflict("Cannot start an existing Agent")
        if not bound.had_snapshot and bound.head:
            raise InvalidCheckpoint("Unexpected checkpoint before Agent entry")
        executor = ToolExecutor(
            view, default_timeout_seconds=config.default_tool_timeout_seconds
        )

        async def verify_tools(snapshot: AgentState | None) -> None:
            if snapshot is not None and self.graph.validate_tools:
                await self.graph.validate_tools(snapshot, executor, bound.read_tools)

        async def finish(state):
            result = self._checked_result(state, run, identity, config)
            if dependencies.receipts is not None and not isinstance(
                result, AgentStopped
            ):
                await restore_requests(
                    bound.materials, result.usage.steps, dependencies.receipts
                )
                await bound.execution.ensure_active()
            return result

        if bound.had_snapshot and (
            not bound.head or bound.head.payload.format == "agent-state"
        ):
            state = self._restore_terminal(
                bound.head.payload if bound.head else None, run, identity, view
            )
            await verify_tools(state)
            await bound.execution.ensure_active()
            emit("agent_restored")
            return await finish(state)
        saver = AgentCheckpointer(
            writer=bound.writer,
            head=bound.head,
            run_id=run.run_id,
            identity=identity,
            view=view,
            graph=self.graph,
            limits=config.limits,
            allow_regeneration=allow_regeneration,
        )
        state = saver.terminal
        if state is None:
            live = AgentRuntimeContext(
                input=input,
                config=config,
                dependencies=dependencies,
                execution=bound.execution,
                materials=bound.materials,
                tool_view=view,
                tool_executor=executor,
                begin_model=saver.begin_model,
                on_text=on_text,
            )
            builder = self.graph.build()
            if (
                builder.compiled
                or builder.state_schema is not AgentState
                or builder.context_schema is not AgentRuntimeContext
            ):
                raise ConfigurationError(
                    "Expected a fresh AgentState graph with AgentRuntimeContext"
                )
            graph = builder.compile(checkpointer=saver)
            await bound.execution.ensure_active()
            options = {
                "configurable": {"thread_id": run.run_id},
                "recursion_limit": max(10007, 3 * config.limits.max_steps + 3),
            }
            if saver.position:
                await verify_tools(await saver.check_tasks(graph, options))
                emit("agent_restored")
            elif resuming:
                emit("agent_started")
            output = await graph.ainvoke(
                None if saver.position else initial_state(identity),
                config=options,
                context=live,
                durability="sync",
            )
            state = saver.terminal
            if state is None or state != output:
                raise InvalidCheckpoint("Graph did not confirm its terminal checkpoint")
        else:
            emit("agent_restored")
        await verify_tools(state)
        await bound.execution.ensure_active()
        return await finish(state)

    @staticmethod
    def _checked_result(
        state: AgentState,
        run: RunContext,
        identity: RecoveryIdentity,
        config: AgentConfig,
    ) -> AgentResult:
        emit("agent_finalizing", steps=state["steps"])
        result = result_from_state(state, run_id=run.run_id)
        if state["input_fingerprint"] != input_fingerprint(identity):
            raise InvalidCheckpoint("Graph changed Agent identity")
        if result.usage.steps > config.limits.max_steps:
            raise InvalidCheckpoint("Graph exceeded the configured step limit")
        if state["answer"] is not None and check_response_usage(
            limits=config.limits,
            reported_tokens=result.usage.reported_tokens,
            unknown_usage_steps=result.usage.unknown_usage_steps,
        ):
            raise InvalidCheckpoint("Answer violates the configured token budget")
        return result

    @staticmethod
    def _restore_terminal(
        payload: CheckpointPayload | None,
        run: RunContext,
        identity: RecoveryIdentity,
        view: ToolView,
    ) -> AgentState:
        if payload is None:
            raise RecoveryResourceMissing("Missing Agent execution position")
        if payload.format != "agent-state" or payload.version != str(SCHEMA_VERSION):
            raise RecoveryIncompatible("Unsupported Agent checkpoint format or version")
        state = restore_state(
            payload.data,
            run_id=run.run_id,
            identity=identity,
            expected_tools=view.model_tools(),
        )
        if state["answer"] is None and state["stop_reason"] is None:
            # A state snapshot alone cannot identify the next LangGraph task.
            raise RecoveryResourceMissing(
                "Nonterminal Agent requires a graph execution position"
            )
        return state
