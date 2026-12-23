"""Production Runtime, test graphs only. No model provider or ReAct strategy."""

import asyncio
from uuid import uuid4

import pytest
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime as GraphRuntime
from langgraph.types import Send

from ai_read_harness.agent import (
    AgentCompleted,
    AgentDependencies,
    AgentInput,
    AgentRunner,
    AgentRuntimeContext,
    AgentState,
    AgentStopped,
    AgentStopReason,
    GraphDefinition,
    GraphIdentity,
)
from ai_read_harness.agent.state import (
    ModelDecision,
    TurnToolResult,
    commit_turn_update,
    dump_state,
    initial_state,
)
from ai_read_harness.checkpoints import (
    CheckpointConflict,
    CheckpointPayload,
    InvalidCheckpoint,
    RecoveryIncompatible,
    RecoveryResourceMissing,
    WorkflowIdentity,
)
from ai_read_harness.context import ContextPipeline
from ai_read_harness.exceptions import RunControlError
from ai_read_harness.models import (
    ModelBehavior,
    ModelCapabilities,
    ModelMessage,
    ModelToolCall,
)
from ai_read_harness.run.models import RunOptions
from ai_read_harness.run.result import RunCompleted, RunFailed
from ai_read_harness.run.service import RunService
from ai_read_harness.runtime import Runtime
from ai_read_harness.runtime.execution import AgentExecutionFactory
from ai_read_harness.runtime.recovery import RecoveryFactory
from ai_read_harness.tools import ToolRegistry
from ai_read_harness.tools.identity import tool_execution_id
from ai_read_harness.workflows import PydanticInputCodec


class Model:
    behavior = ModelBehavior(
        provider="local", behavior_version="1", counting_version="1", generation={}
    )

    def capabilities(self, model):
        assert model == "m"
        return ModelCapabilities(context_window=500, supports_tools=True)


def arguments(context, input, config):
    return dict(
        context=context,
        input=input,
        config=config,
        dependencies=AgentDependencies(
            model=Model(), registry=ToolRegistry(), context_builder=ContextPipeline()
        ),
        resource_scope={"resource": "book"},
    )


def make_runner(runtime, build, version="1"):
    return AgentRunner(
        graph=GraphDefinition(
            identity=GraphIdentity(name="test", version=version), build=build
        ),
        host=AgentExecutionFactory(runtime=runtime),
    )


class Flow:
    identity = WorkflowIdentity(name="probe", version="1")
    input_codec = PydanticInputCodec(AgentInput, version="1")


def single(node):
    graph = StateGraph(AgentState, context_schema=AgentRuntimeContext)
    graph.add_node("probe", node)
    graph.add_edge(START, "probe")
    graph.add_edge("probe", END)
    return graph


def test_runner_isolation_and_single_entry(backend, agent):
    async def check(repo, other):
        runtime = Runtime(repository=repo)
        config = agent()["config"]
        graphs, live = [], []

        async def probe(state, runtime: GraphRuntime[AgentRuntimeContext]):
            ctx = runtime.context
            live.append(ctx)
            assert set(state) == set(AgentState.__annotations__)
            assert (
                ctx.execution.context
                is ctx.tool_executor.context
                is ctx.tool_view.context
            )
            assert ctx.materials.context is ctx.execution.context
            await ctx.execution.ensure_active()
            ctx.on_text(ctx.input.task)
            return {"answer": ctx.input.task, "steps": 1, "reported_tokens": 3}

        def build():
            graphs.append(single(probe))
            return graphs[-1]

        runner = make_runner(runtime, build)

        class Example(Flow):
            async def run(self, input, *, context):
                args = arguments(context, input, config)
                with pytest.raises(RecoveryIncompatible):
                    await runner.resume(**args)
                with pytest.raises(RunControlError):
                    await make_runner(Runtime(repository=repo), build).run(**args)
                chunks = []
                results = await asyncio.gather(
                    *(runner.run(**args, on_text=chunks.append) for _ in range(2)),
                    return_exceptions=True,
                )
                for item in results:
                    if isinstance(item, BaseException) and not isinstance(
                        item, CheckpointConflict
                    ):
                        raise item
                assert sum(isinstance(x, CheckpointConflict) for x in results) == 1
                assert chunks == [input.task]
                return next(x for x in results if isinstance(x, AgentCompleted))

        service = RunService(runtime=runtime)
        for task in ("first", "second"):
            result = await service.run(workflow=Example(), input=AgentInput(task=task))
            assert isinstance(result, RunCompleted)
            assert (
                result.output.answer == task and result.output.usage.total_tokens == 3
            )
            with pytest.raises(RunControlError):
                await live[-1].execution.ensure_active()
        assert len(graphs) == 2 and graphs[0] is not graphs[1]
        assert live[0].tool_executor is not live[1].tool_executor

    backend(check)


@pytest.mark.parametrize(
    "case",
    ["terminal", "before", "missing", "active", "changed", "corrupt", "no_evidence"],
)
def test_runner_resume(backend, agent, case):
    async def check(repo, other):
        first, second = Runtime(repository=repo), Runtime(repository=other)
        factory = RecoveryFactory(runtime=first)
        config = agent()["config"]
        entries = []

        async def probe(state, runtime: GraphRuntime[AgentRuntimeContext]):
            entries.append(runtime.context.execution.context.attempt)
            return {"stop_reason": AgentStopReason.REQUIRED_CONTEXT_MISSING}

        def build():
            return single(probe)

        class Example(Flow):
            async def run(self, input, *, context):
                args = arguments(context, input, config)
                identity = make_runner(first, build).recovery_identity(**args)
                assert identity == agent()["identity"]
                if case == "before":
                    wf = await factory.workflow_checkpoints(context=context)
                    position = await wf.commit(
                        commit_id=uuid4(),
                        expected_revision=None,
                        payload=CheckpointPayload(
                            format="test", version="1", data=b"before"
                        ),
                    )
                    await factory.record_before_agent(
                        context=context, position=position, identity=identity
                    )
                elif case != "no_evidence":
                    bound = await factory.prepare_agent(
                        context=context, config=config, identity=identity
                    )
                    if case != "missing":
                        state = initial_state(identity)
                        if case != "active":
                            state.update(steps=2, answer="saved", reported_tokens=8)
                        await bound.checkpoints.commit(
                            commit_id=uuid4(),
                            expected_revision=None,
                            payload=CheckpointPayload(
                                format="agent-state",
                                version="3",
                                data=b"bad" if case == "corrupt" else dump_state(state),
                            ),
                        )
                raise asyncio.CancelledError()

            async def resume(self, input, *, context):
                runner = make_runner(second, build, "2" if case == "changed" else "1")
                args = arguments(context, input, config)
                with pytest.raises(RecoveryIncompatible):
                    await runner.run(**args)
                expected = {
                    "missing": RecoveryResourceMissing,
                    "active": RecoveryResourceMissing,
                    "changed": RecoveryIncompatible,
                    "corrupt": InvalidCheckpoint,
                    "no_evidence": RecoveryResourceMissing,
                }
                if case in expected:
                    with pytest.raises(expected[case]):
                        await runner.resume(**args)
                    return "refused"
                return await runner.resume(**args)

        with pytest.raises(asyncio.CancelledError):
            await RunService(runtime=first).run(
                workflow=Example(),
                input=AgentInput(task="test"),
                options=RunOptions(run_id="r"),
            )
        result = await RunService(runtime=second).resume(workflow=Example(), run_id="r")
        assert isinstance(result, RunCompleted)
        if case == "before":
            assert (
                isinstance(result.output, AgentStopped)
                and result.output.usage.steps == 0
            )
        elif case == "terminal":
            assert (
                result.output.answer == "saved"
                and result.output.usage.total_tokens == 8
            )
        else:
            assert result.output == "refused"
        assert entries == ([2] if case == "before" else [])

    backend(check)


def test_send_merge_and_clear(backend, agent):
    async def check(repo, other):
        runtime = Runtime(repository=repo)
        barrier = asyncio.Barrier(2)
        joined = []

        def decide(state):
            message = ModelMessage(
                role="assistant",
                tool_calls=tuple(
                    ModelToolCall(
                        provider_call_id=str(i), name="probe__test", arguments={}
                    )
                    for i in range(2)
                ),
            )
            return {
                "decision": ModelDecision(
                    decision_id="d", message=message, available_tools=()
                ),
                "steps": 1,
            }

        async def branch(index, runtime: GraphRuntime[AgentRuntimeContext]):
            await asyncio.wait_for(barrier.wait(), timeout=3)
            run_id = runtime.context.execution.context.run_id
            key = tool_execution_id(run_id, 1, index)
            return {
                "current_results": {
                    key: TurnToolResult(
                        call_id=key,
                        index=index,
                        arguments={},
                        payload={"output": index},
                    )
                }
            }

        def join(state, runtime: GraphRuntime[AgentRuntimeContext]):
            update = commit_turn_update(
                state, run_id=runtime.context.execution.context.run_id
            )
            joined.append([r.index for r in update["committed_turns"][0].results])
            return update

        def build():
            graph = StateGraph(AgentState, context_schema=AgentRuntimeContext)
            graph.add_node("decide", decide)
            graph.add_node("branch", branch)
            graph.add_node("join", join)
            graph.add_node("finish", lambda state: {"steps": 2, "answer": "ok"})
            graph.add_edge(START, "decide")
            graph.add_conditional_edges(
                "decide", lambda state: [Send("branch", i) for i in (1, 0)]
            )
            graph.add_edge("branch", "join")
            graph.add_edge("join", "finish")
            graph.add_edge("finish", END)
            return graph

        class Example(Flow):
            async def run(self, input, *, context):
                return await make_runner(runtime, build).run(
                    **arguments(context, input, agent()["config"])
                )

        result = await RunService(runtime=runtime).run(
            workflow=Example(), input=AgentInput(task="test")
        )
        assert isinstance(result, RunCompleted) and result.output.answer == "ok"
        assert joined == [[0, 1]]

    backend(check)


@pytest.mark.parametrize("case", ["fault", "unfinished", "forged", "steps"])
def test_invalid_graph_results(backend, agent, case):
    async def check(repo, other):
        runtime = Runtime(repository=repo)
        errors = []

        def probe(state):
            if case == "fault":
                raise RuntimeError("private")
            if case == "unfinished":
                return {"steps": 1}
            if case == "steps":
                return {"steps": 4, "answer": "invalid"}
            return {"steps": 1, "answer": "invalid", "input_fingerprint": "0" * 64}

        class Example(Flow):
            async def run(self, input, *, context):
                try:
                    return await make_runner(runtime, lambda: single(probe)).run(
                        **arguments(context, input, agent()["config"])
                    )
                except (RuntimeError, InvalidCheckpoint) as exc:
                    errors.append(type(exc))
                    raise

        result = await RunService(runtime=runtime).run(
            workflow=Example(), input=AgentInput(task="test")
        )
        assert isinstance(result, RunFailed)
        assert errors == [RuntimeError if case == "fault" else InvalidCheckpoint]

    backend(check)
