"""3.4 acceptance. Fixed two-response test Workflow, no production graph or provider."""

import asyncio
import json
from builtins import ExceptionGroup
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest

from ai_read_harness.agent.config import AgentConfig, AgentLimits
from ai_read_harness.agent.context import build_context_call, check_prepared_request
from ai_read_harness.agent.execution import ToolExecutionRequest
from ai_read_harness.agent.identity import build_input_identity
from ai_read_harness.agent.input import AgentInput
from ai_read_harness.agent.result import AgentCompleted, AgentStopped, result_from_state
from ai_read_harness.agent.state import (
    ModelDecision,
    TurnToolResult,
    commit_turn_update,
    dump_state,
    initial_state,
    merge_tool_results,
    restore_state,
    result_delta,
)
from ai_read_harness.agent.stopping import AgentStopReason, check_after_model
from ai_read_harness.context import ContextPipeline, PreparedModelRequest
from ai_read_harness.models import (
    FinishReason,
    InputTokenCount,
    ModelBehavior,
    ModelCapabilities,
    ModelMessage,
    ModelResponse,
    ModelSettings,
    ModelToolCall,
    ModelUsage,
    reported_token_total,
)
from ai_read_harness.models.exceptions import LLMConnectionError
from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.checkpoints.exceptions import RecoveryIncompatible
from ai_read_harness.run.attempt import RunAttemptOutcome
from ai_read_harness.run.exceptions import RunOwnershipLost
from ai_read_harness.run.models import RunOptions
from ai_read_harness.run.result import RunCancelled, RunCompleted, RunFailed
from ai_read_harness.run.service import RunService
from ai_read_harness.runtime import Runtime
from ai_read_harness.runtime.execution import AgentExecutionFactory
from ai_read_harness.storage.memory import InMemoryRunRepository, MemoryStore
from ai_read_harness.tools import (
    ToolBinding,
    ToolEffect,
    ToolExecutionStatus,
    ToolExecutor,
    ToolOutcomeUnknown,
    ToolRegistry,
    ToolResolution,
)

TOOL = "catalog__read"
CONFIG = AgentConfig(
    name="acceptance",
    instructions="Return the two catalog entries in order.",
    model_settings=ModelSettings(model="scripted", max_output_tokens=128),
    limits=AgentLimits(max_steps=2, max_parallel_tools=2),
    allowed_tools=(TOOL,),
    model_timeout_seconds=5,
    default_tool_timeout_seconds=5,
)


class ScriptedModel:
    behavior = ModelBehavior(
        provider="test", behavior_version="1", counting_version="1", generation={}
    )

    def __init__(self, scenario):
        self.scenario = scenario
        self.requests = []
        self.fragments = []
        self.late = None

    def capabilities(self, model):
        return ModelCapabilities(
            context_window=8192,
            supports_tools=True,
            supports_streaming=self.scenario != "fallback",
        )

    def count_input_tokens(self, request):
        return InputTokenCount(tokens=len(request.model_dump_json()), precision="exact")

    async def invoke(self, request, *, timeout_seconds, on_text=None):
        self.requests.append(request)
        assert 0 < timeout_seconds <= CONFIG.model_timeout_seconds
        assert [t.name for t in request.tools] == [TOOL]
        replies = [m for m in request.messages if m.role == "tool"]
        if not replies:
            return ModelResponse(
                finish_reason=FinishReason.TOOL_CALLS,
                usage=ModelUsage(total_tokens=17),
                message=ModelMessage(
                    role="assistant",
                    tool_calls=tuple(
                        ModelToolCall(
                            provider_call_id=f"provider-{key}",
                            name=TOOL,
                            arguments={"key": key},
                        )
                        for key in ("A", "B")
                    ),
                ),
            )
        assert [m.tool_call_id for m in replies] == ["provider-A", "provider-B"]
        parts = [json.loads(m.content)["output"] for m in replies]
        if on_text is not None:
            self.late = on_text
            on_text(parts[0])
            if self.scenario == "disconnect":
                raise LLMConnectionError("private provider diagnostic")
            on_text(parts[1])
        return ModelResponse(
            finish_reason=FinishReason.STOP,
            message=ModelMessage(role="assistant", content=" ".join(parts)),
            usage=ModelUsage(input_tokens=9, output_tokens=4),
        )


class CatalogWorkflow:
    identity = WorkflowIdentity(name="catalog-acceptance", version="1")

    def __init__(self, runtime, scenario="normal"):
        self.factory = AgentExecutionFactory(runtime=runtime)
        self.scenario = scenario
        self.snapshots = {}  # Test host only. No claim of transactional checkpoint persistence.
        self.identities = {}
        self.errors = []
        self.models = {}
        self.entries = Counter()
        self.orders = {}
        self.receipts = {}
        self.paused = asyncio.Event()
        self.stopped = asyncio.Event()
        self.config = CONFIG
        if scenario == "limit":
            self.config = CONFIG.model_copy(update={"limits": AgentLimits(max_steps=1)})
        self.registry = ToolRegistry()
        self.registry.register(
            ToolBinding(
                source="catalog",
                name="read",
                description="Read an entry",
                effect=ToolEffect.READ_ONLY,
                handler=self.read,
                input_schema={
                    "type": "object",
                    "required": ["key"],
                    "properties": {"key": {"enum": ["A", "B"]}},
                },
            )
        )

    async def read(self, call, context):
        key = call.arguments["key"]
        self.entries[context.run_id, key] += 1
        value = f"{context.run_id}-{key}"
        self.receipts[call.call_id] = value
        if key == "A":
            # B reaches its durable-in-memory settlement before A may return.
            await self.orders[context.run_id].wait()
            if self.scenario == "inflight" and context.attempt == 1:
                self.paused.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    self.stopped.set()
        return value

    async def run(self, input, *, context):
        return await self._execute(input, context=context)

    async def resume(self, input, *, context):
        return await self._execute(input, context=context)

    async def _execute(self, input, *, context):
        try:
            return await self._run(input, context)
        except Exception as error:
            # The public Run failure deliberately redacts underlying exceptions.
            self.errors.append(error)
            raise

    async def _run(self, input, context):
        execution = await self.factory.create(context=context, config=self.config)
        run = execution.context
        key = run.run_id
        model = self.models.setdefault(key, ScriptedModel(self.scenario))
        view = self.registry.view(run, allowed_names=self.config.allowed_tools)
        pipeline = ContextPipeline()
        caps = model.capabilities(self.config.model_settings.model)
        identity = build_input_identity(
            input=input,
            config=self.config,
            view=view,
            context_builder=pipeline,
            graph_name=self.identity.name,
            graph_version=self.identity.version,
            behavior=model.behavior,
            capabilities=caps,
            resource_scope={"catalog": key},
        )
        original = self.identities.setdefault(key, identity)
        state = (
            restore_state(
                self.snapshots[key],
                run_id=key,
                identity=identity,
                stored_identity=original,
                expected_tools=view.model_tools(),
            )
            if key in self.snapshots
            else initial_state(identity)
        )

        async def respond():
            call = build_context_call(
                input=input,
                config=self.config,
                state=state,
                run=run,
                view=view,
                capabilities=caps,
            )
            prepared = await pipeline.build(
                call,
                count_input_tokens=model.count_input_tokens,
                ensure_active=execution.ensure_active,
            )
            assert isinstance(prepared, PreparedModelRequest)
            assert (
                await check_prepared_request(
                    prepared=prepared,
                    call=call,
                    config=self.config,
                    state=state,
                    view=view,
                    model=model,
                )
                is None
            )
            response = await execution.invoke_model(
                model,
                prepared.request,
                timeout_seconds=self.config.model_timeout_seconds,
                on_text=model.fragments.append,
            )
            state["steps"] += 1
            state["reported_tokens"] += reported_token_total(response.usage)
            state["stop_reason"] = check_after_model(
                limits=self.config.limits,
                steps=state["steps"],
                reported_tokens=state["reported_tokens"],
                unknown_usage_steps=state["unknown_usage_steps"],
                finish_reason=response.finish_reason,
            )
            return response.message

        if not state["steps"]:
            message = await respond()
            if not state["stop_reason"]:
                state["decision"] = ModelDecision(
                    decision_id="first",
                    message=message,
                    available_tools=view.model_tools(),
                )
            self.snapshots[key] = dump_state(state)
        if decision := state["decision"]:
            self.orders[key] = asyncio.Event()
            executor = ToolExecutor(
                view, default_timeout_seconds=self.config.default_tool_timeout_seconds
            )

            async def lookup(i, call):
                request = ToolExecutionRequest(
                    decision_id=decision.decision_id,
                    step=state["steps"],
                    index=i,
                    name=call.name,
                    arguments=call.arguments,
                )
                result = await execution.execute_tool(executor, request)
                assert result.error_code is None
                if i == 1:
                    self.orders[key].set()
                return TurnToolResult(
                    call_id=result.call.call_id,
                    index=i,
                    arguments=result.call.arguments,
                    payload={"output": result.output},
                )

            async with asyncio.TaskGroup() as group:
                tasks = [
                    group.create_task(lookup(i, c))
                    for i, c in enumerate(decision.message.tool_calls)
                ]
            if self.scenario == "settled" and run.attempt == 1:
                self.paused.set()
                await asyncio.Event().wait()
            for task in reversed(tasks):
                delta = result_delta(
                    state, task.result(), run_id=key, decision_id=decision.decision_id
                )
                state["current_results"] = merge_tool_results(
                    state["current_results"], delta
                )
            update = commit_turn_update(state, run_id=key)
            state.update(update)
            state["current_results"] = update["current_results"].value
            self.snapshots[key] = dump_state(state)
            if self.scenario == "committed" and run.attempt == 1:
                self.paused.set()
                await asyncio.Event().wait()

        if not state["answer"] and not state["stop_reason"]:
            state["answer"] = (await respond()).content
            self.snapshots[key] = dump_state(state)
        if self.scenario == "terminal" and run.attempt == 1:
            self.paused.set()
            await asyncio.Event().wait()
        return result_from_state(state, run_id=key)


def check_completion(result, workflow):
    assert isinstance(result, RunCompleted)
    assert isinstance(result.output, AgentCompleted)
    key = result.run_id
    model = workflow.models[key]
    assert result.output.answer == f"{key}-A {key}-B"
    assert (result.output.usage.steps, result.output.usage.total_tokens) == (2, 30)
    assert len(model.requests) == 2
    assert workflow.entries[key, "A"] == workflow.entries[key, "B"] == 1
    if model.late:
        model.late("stale")
    expected = [] if workflow.scenario == "fallback" else [f"{key}-A", f"{key}-B"]
    assert model.fragments == expected


@pytest.mark.parametrize("scenario", ["normal", "fallback"])
async def test_concurrent_direct_workflows(scenario):
    runtime = Runtime(repository=InMemoryRunRepository())
    workflow = CatalogWorkflow(runtime, scenario)
    service = RunService(runtime=runtime)
    async with asyncio.timeout(8):
        results = await asyncio.gather(
            *(
                service.run(
                    workflow=workflow,
                    input=AgentInput(task="lookup"),
                    options=RunOptions(run_id=f"run-{i}"),
                )
                for i in range(4)
            )
        )
    for result in results:
        check_completion(result, workflow)
        assert (await service.get(result.run_id)).status == result.status


async def test_agent_stop_is_a_successful_workflow_without_tool_dispatch():
    runtime = Runtime(repository=InMemoryRunRepository())
    workflow = CatalogWorkflow(runtime, "limit")
    result = await RunService(runtime=runtime).run(
        workflow=workflow, input=AgentInput(task="lookup")
    )
    assert isinstance(result, RunCompleted) and isinstance(result.output, AgentStopped)
    assert result.output.reason is AgentStopReason.STEP_LIMIT
    assert result.output.usage.steps == 1 and not workflow.entries


async def test_disconnect_after_tool_turn_does_not_retry_or_publish_answer():
    runtime = Runtime(repository=InMemoryRunRepository())
    workflow = CatalogWorkflow(runtime, "disconnect")
    result = await RunService(runtime=runtime).run(
        workflow=workflow, input=AgentInput(task="lookup")
    )
    assert isinstance(result, RunFailed)
    model = workflow.models[result.run_id]
    assert len(model.requests) == 2 and model.late is not None
    model.late("stale")
    assert model.fragments == [f"{result.run_id}-A"]
    assert "private provider diagnostic" not in result.model_dump_json()


async def test_cancellation_during_parallel_tools_prevents_second_model_call():
    runtime = Runtime(repository=InMemoryRunRepository())
    service = RunService(runtime=runtime)
    workflow = CatalogWorkflow(runtime, "inflight")
    async with asyncio.timeout(5):
        task = asyncio.create_task(
            service.run(
                workflow=workflow,
                input=AgentInput(task="lookup"),
                options=RunOptions(run_id="cancel"),
            )
        )
        await workflow.paused.wait()
        await service.cancel("cancel")
        assert isinstance(await task, RunCancelled)
        await workflow.stopped.wait()
    assert len(workflow.models["cancel"].requests) == 1


class Clock:
    now_value = datetime(2026, 12, 17, tzinfo=UTC)

    def now(self):
        return self.now_value


@pytest.mark.parametrize(
    ("scenario", "fault"),
    [
        ("inflight", None),
        ("settled", None),
        ("committed", None),
        ("terminal", None),
        ("inflight", "no_receipt"),
        ("terminal", "changed_input"),
    ],
)
async def test_lease_takeover_and_snapshot_replay(scenario, fault):
    clock = Clock()
    verified = []

    async def verify(snapshot):
        assert workflow.stopped.is_set()
        verified.append(snapshot.record.index)
        if fault == "no_receipt":
            return None
        return ToolResolution(
            attempt_id=snapshot.latest.attempt_id,
            outcome=ToolExecutionStatus.SUCCEEDED,
            result=workflow.receipts[snapshot.record.call_id],
        )

    runs = InMemoryRunRepository(MemoryStore(clock=clock, tool_verifier=verify))
    runtime = Runtime(repository=runs)
    workflow = CatalogWorkflow(runtime, scenario)
    data = AgentInput(task="lookup")
    await runs.create(
        run_id="resume", workflow=workflow.identity, effective_timeout_seconds=60
    )
    first = await runs.acquire(run_id="resume", lease_seconds=10)
    async with asyncio.timeout(6):
        previous = asyncio.create_task(
            runtime.execute(attempt=first, workflow=workflow, input=data)
        )
        await workflow.paused.wait()
        clock.now_value += timedelta(seconds=11)
        successor = await runs.acquire(run_id="resume", lease_seconds=10)
        with pytest.raises(RunOwnershipLost):
            await previous
        if scenario == "inflight":
            await workflow.stopped.wait()
        prior_snapshot = workflow.snapshots["resume"]
        if fault == "changed_input":
            data = AgentInput(task="another task")
        result = await runtime.execute(attempt=successor, workflow=workflow, input=data)
    if fault:
        assert isinstance(result, RunFailed)
        assert workflow.snapshots["resume"] == prior_snapshot
        assert workflow.entries == Counter({("resume", "A"): 1, ("resume", "B"): 1})
        if fault == "changed_input":
            assert isinstance(workflow.errors[-1], RecoveryIncompatible)
            assert len(workflow.models["resume"].requests) == 2
        else:
            error = workflow.errors[-1]
            assert isinstance(error, ExceptionGroup)
            assert error.subgroup(ToolOutcomeUnknown) is not None
            assert len(workflow.models["resume"].requests) == 1
    else:
        check_completion(result, workflow)
    assert verified == ([0] if scenario == "inflight" else [])
    assert successor.run.deadline_at == first.run.deadline_at
    assert [a.outcome for a in await runs.list_attempts("resume")] == [
        RunAttemptOutcome.OWNERSHIP_LOST,
        RunAttemptOutcome.FINISHED,
    ]
