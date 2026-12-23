"""Production ReAct graph with a real in-process Runtime and scripted model."""

import asyncio
import json

import pytest
from ai_read_harness.agent import (
    AgentCompleted,
    AgentConfig,
    AgentDependencies,
    AgentInput,
    AgentLimits,
    AgentRunner,
    PolicyIdentity,
    AgentStopped,
    AgentStopReason,
)
from ai_read_harness.agent.state import initial_state
from ai_read_harness.agent.strategies.react import REACT
from ai_read_harness.agent.strategies.react.routing import route_model
from ai_read_harness.checkpoints import InvalidCheckpoint, WorkflowIdentity
from ai_read_harness.context import ContextPipeline
from ai_read_harness.exceptions import ToolExecutionError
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
)
from ai_read_harness.run.models import RunOptions
from ai_read_harness.run.result import RunCancelled, RunCompleted, RunFailed
from ai_read_harness.run.service import RunService
from ai_read_harness.runtime import Runtime
from ai_read_harness.runtime.execution import AgentExecutionFactory
from ai_read_harness.storage.memory import InMemoryRunRepository
from ai_read_harness.tools import (
    ToolBinding,
    ToolEffect,
    ToolOutcomeUnknown,
    ToolRegistry,
)

READ = "catalog__read"


def calls(*keys):
    return ModelResponse(
        finish_reason=FinishReason.TOOL_CALLS,
        usage=ModelUsage(total_tokens=10),
        message=ModelMessage(
            role="assistant",
            tool_calls=tuple(
                ModelToolCall(
                    provider_call_id=f"p{i}",
                    name=READ if isinstance(key, int) else key,
                    arguments={"key": key if isinstance(key, int) else 1},
                )
                for i, key in enumerate(keys)
            ),
        ),
    )


ANSWER = ModelResponse(
    finish_reason=FinishReason.STOP,
    message=ModelMessage(role="assistant", content="done"),
    usage=ModelUsage(input_tokens=2, output_tokens=3),
)


class Example:
    identity = WorkflowIdentity(name="test-react", version="1")
    behavior = ModelBehavior(
        provider="test", behavior_version="1", counting_version="1", generation={}
    )

    def __init__(
        self,
        *responses,
        steps=4,
        budget=None,
        parallel=3,
        streaming=True,
        progress=None,
        stalled=None,
        fallback=None,
    ):
        self.responses = iter(responses)
        settings = dict(
            name="example",
            instructions="Look up the requested data.",
            model_settings=ModelSettings(model="scripted", max_output_tokens=32),
            limits=AgentLimits(
                max_steps=steps,
                max_total_tokens=budget,
                max_parallel_tools=parallel,
                max_stalled_turns=stalled,
            ),
            allowed_tools=(READ, "catalog__write", "catalog__unknown"),
            model_timeout_seconds=5,
            default_tool_timeout_seconds=5,
        )
        if fallback is not None:
            settings["fallback_instructions"] = fallback
        self.config = AgentConfig(**settings)
        self.progress = progress
        self.streaming = streaming
        self.requests = []
        self.fragments = []
        self.executed = []
        self.error = None
        self.handler = self.read
        self.checks = ()

    def capabilities(self, model):
        return ModelCapabilities(
            context_window=8192, supports_tools=True, supports_streaming=self.streaming
        )

    def count_input_tokens(self, request):
        return InputTokenCount(tokens=20, precision="exact")

    async def invoke(self, request, *, timeout_seconds, on_text=None):
        self.requests.append(request)
        response = next(self.responses)
        if on_text and response.message.content:
            on_text(response.message.content)
        return response

    async def read(self, call, context):
        self.executed.append(call)
        key = call.arguments["key"]
        if key == 9:
            raise ToolExecutionError("private diagnostic")
        if key == 8:
            raise OSError("unconfirmed")
        return key

    async def run(self, input, *, context):
        return await self.enter(self.runner.run, input, context=context)

    async def enter(self, entry, input, *, context):
        registry = ToolRegistry()
        for name, effect in (
            ("read", ToolEffect.READ_ONLY),
            ("write", ToolEffect.MUTATING),
            ("unknown", ToolEffect.UNKNOWN),
        ):
            registry.register(
                ToolBinding(
                    source="catalog",
                    name=name,
                    effect=effect,
                    handler=self.handler,
                    description="test",
                    input_schema={
                        "type": "object",
                        "required": ["key"],
                        "properties": {"key": {"type": "integer", "minimum": 0}},
                    },
                )
            )
        try:
            return await entry(
                context=context,
                input=input,
                config=self.config,
                resource_scope={},
                dependencies=AgentDependencies(
                    model=self,
                    registry=registry,
                    context_builder=ContextPipeline(),
                    checks=self.checks,
                    progress=self.progress,
                ),
                on_text=self.fragments.append,
            )
        except Exception as error:
            self.error = error
            raise

    def execute(self, *, failure=False):
        runtime = Runtime(repository=InMemoryRunRepository())
        self.runner = AgentRunner(
            graph=REACT, host=AgentExecutionFactory(runtime=runtime)
        )
        result = asyncio.run(
            RunService(runtime=runtime).run(
                workflow=self, input=AgentInput(task="read")
            )
        )
        if failure:
            assert isinstance(result, RunFailed)
            return self.error
        if self.error:
            raise self.error
        assert isinstance(result, RunCompleted)
        return result.output

    def replies(self):
        return [
            (m.tool_call_id, json.loads(m.content))
            for m in self.requests[-1].messages
            if m.role == "tool"
        ]


@pytest.mark.parametrize("parallel", [2, 3])
def test_parallel_fan_in_and_repeated_tool(parallel):
    example = Example(
        calls(0, 1, 2, 3, 4), calls(0), ANSWER, parallel=parallel, steps=3
    )
    gate = asyncio.Event()
    sibling_done = asyncio.Event()
    active = peak = 0
    finished = []

    async def read(call, context):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active == parallel:
            gate.set()
        await gate.wait()
        if call.arguments["key"] == 0:
            await sibling_done.wait()
        value = await example.read(call, context)
        finished.append(value)
        sibling_done.set()
        active -= 1
        return value

    example.handler = read
    result = example.execute()
    assert isinstance(result, AgentCompleted) and result.answer == "done"
    assert result.usage.steps == 3 and result.usage.total_tokens == 25
    assert example.fragments == ["done"]
    assert peak == parallel and finished[0] != 0
    assert len({c.call_id for c in example.executed}) == 6
    assert example.replies() == [(f"p{i}", {"output": i}) for i in range(5)] + [
        ("p0", {"output": 0})
    ]


def test_safe_mixed_feedback():
    example = Example(
        calls(1, 9, -1, "catalog__secret", "catalog__write", "catalog__unknown"), ANSWER
    )
    assert example.execute().answer == "done"
    assert sorted(c.arguments["key"] for c in example.executed) == [1, 9]
    assert example.replies() == [
        ("p0", {"output": 1}),
        ("p1", {"error_code": "TOOL_EXECUTION_ERROR"}),
        ("p2", {"error_code": "TOOL_SCHEMA_VIOLATION"}),
        *((f"p{i}", {"error_code": "TOOL_NOT_AVAILABLE"}) for i in range(3, 6)),
    ]
    assert "private diagnostic" not in example.requests[-1].model_dump_json()


class ValueProgress:
    identity = PolicyIdentity(name="test.progress", version="1", configuration={})

    def evidence_keys(self, *, tool, arguments, payload):
        output = payload.get("output")
        if type(output) is not int:
            return frozenset()
        return frozenset({f"value:{output}"})


FALLBACK = "ANSWER_FROM_MODEL_KNOWLEDGE"


def test_progress_limit_degrades_to_model_knowledge():
    example = Example(
        calls(1),
        calls(1),
        calls(1),
        ANSWER,
        steps=6,
        stalled=2,
        progress=ValueProgress(),
        fallback=FALLBACK,
    )
    result = example.execute()
    assert isinstance(result, AgentCompleted) and result.answer == "done"
    assert result.usage.steps == 4
    assert len(example.requests) == 4
    assert READ in [t.name for t in example.requests[0].tools]
    assert example.requests[-1].tools == ()
    assert FALLBACK in example.requests[-1].messages[1].content
    assert len(example.executed) == 3


def test_new_evidence_resets_progress():
    example = Example(
        calls(1),
        calls(1),
        calls(2),
        calls(2),
        ANSWER,
        steps=6,
        stalled=2,
        progress=ValueProgress(),
        fallback=FALLBACK,
    )
    result = example.execute()
    assert isinstance(result, AgentCompleted) and result.answer == "done"
    assert result.usage.steps == 5
    assert all(example.requests[-1].tools)
    assert FALLBACK not in example.requests[-1].messages[1].content
    assert len(example.executed) == 4


def test_step_guard_reserves_final_answer():
    example = Example(
        calls(1),
        calls(2),
        ANSWER,
        steps=3,
        stalled=2,
        progress=ValueProgress(),
        fallback=FALLBACK,
    )
    result = example.execute()
    assert isinstance(result, AgentCompleted) and result.answer == "done"
    assert result.usage.steps == 3
    assert example.requests[-1].tools == ()
    assert FALLBACK in example.requests[-1].messages[1].content
    assert len(example.executed) == 2


def test_degraded_model_tool_call_fails_safely():
    example = Example(
        calls(1),
        calls(2),
        steps=2,
        stalled=2,
        progress=ValueProgress(),
        fallback=FALLBACK,
    )
    result = example.execute()
    assert isinstance(result, AgentStopped)
    assert result.reason is AgentStopReason.FALLBACK_FAILED
    assert result.usage.steps == 2
    assert len(example.executed) == 1


def test_unknown_outcome_is_not_feedback():
    example = Example(calls(1, 8), ANSWER)
    assert isinstance(example.execute(failure=True), ToolOutcomeUnknown)
    assert len(example.requests) == 1
    assert sum(c.arguments["key"] == 8 for c in example.executed) == 1


@pytest.mark.parametrize(
    "response,budget,reason,steps",
    [
        (calls(1), None, AgentStopReason.STEP_LIMIT, 1),
        (ANSWER, 10, AgentStopReason.TOKEN_BUDGET, 0),
        (
            calls(1).model_copy(update={"usage": None}),
            100,
            AgentStopReason.USAGE_UNVERIFIABLE,
            1,
        ),
        (
            ModelResponse(
                finish_reason=FinishReason.LENGTH,
                message=ModelMessage(role="assistant", content="partial"),
            ),
            None,
            AgentStopReason.OUTPUT_TRUNCATED,
            1,
        ),
        (
            ANSWER.model_copy(update={"usage": ModelUsage(total_tokens=101)}),
            100,
            AgentStopReason.TOKEN_BUDGET,
            1,
        ),
    ],
)
def test_limits(response, budget, reason, steps):
    example = Example(response, steps=1, budget=budget)
    result = example.execute()
    assert isinstance(result, AgentStopped) and result.reason is reason
    assert result.usage.steps == len(example.requests) == steps
    assert result.usage.unknown_usage_steps == int(response.usage is None)
    assert not example.executed


def test_unknown_usage_without_budget_and_stream_fallback():
    example = Example(ANSWER.model_copy(update={"usage": None}), streaming=False)
    result = example.execute()
    assert result.answer == "done" and result.usage.total_tokens is None
    assert not example.fragments and len(example.requests) == 1


def test_check_failure_blocks_model():
    class Deny:
        identity = PolicyIdentity(name="deny", version="1", configuration={})

        async def check(self, context, request):
            raise PermissionError()

    example = Example(ANSWER)
    example.checks = (Deny(),)
    assert isinstance(example.execute(failure=True), PermissionError)
    assert not example.requests


def test_router_rejects_missing_or_ambiguous_outcome():
    state = initial_state({})
    with pytest.raises(InvalidCheckpoint):
        route_model(state)
    state.update(steps=1, answer="ok", stop_reason=AgentStopReason.STEP_LIMIT)
    with pytest.raises(InvalidCheckpoint):
        route_model(state)


async def test_cancellation_during_fan_out():
    example = Example(calls(0, 1), ANSWER)
    runtime = Runtime(repository=InMemoryRunRepository())
    example.runner = AgentRunner(
        graph=REACT, host=AgentExecutionFactory(runtime=runtime)
    )
    service = RunService(runtime=runtime)
    started = asyncio.Barrier(3)
    stopped = []

    async def wait_for_cancel(call, context):
        try:
            await started.wait()
            await asyncio.Event().wait()
        finally:
            stopped.append(call.call_id)

    example.handler = wait_for_cancel
    async with asyncio.timeout(5):
        task = asyncio.create_task(
            service.run(
                workflow=example,
                input=AgentInput(task="read"),
                options=RunOptions(run_id="cancel-react"),
            )
        )
        await started.wait()
        await service.cancel("cancel-react")
        assert isinstance(await task, RunCancelled)
        while len(stopped) < 2:
            await asyncio.sleep(0)
    assert len(example.requests) == 1


def test_streaming_failure_does_not_restart():
    example = Example(ANSWER, ANSWER)

    async def disconnect(request, *, timeout_seconds, on_text):
        example.requests.append(request)
        on_text("provisional")
        raise ConnectionError("stream disconnected")

    example.invoke = disconnect
    assert isinstance(example.execute(failure=True), ConnectionError)
    assert example.fragments == ["provisional"] and len(example.requests) == 1
