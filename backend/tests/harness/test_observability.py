"""Public Observer behavior on real Workflow, Runtime and ReAct paths."""

import asyncio
from contextvars import ContextVar

from ai_read_harness.agent import AgentInput, AgentRunner, AgentStopped
from ai_read_harness.agent.strategies.react import REACT
from ai_read_harness.assembly import memory_runtime
from ai_read_harness.events import AgentPhase
from ai_read_harness.observability import (
    LoggingObserver,
    MemoryObserver,
    project_progress,
    telemetry,
)
from ai_read_harness.observability.observer import emit
from ai_read_harness.run.models import RunOptions
from ai_read_harness.run.result import RunCompleted, RunFailed
from ai_read_harness.run.service import RunService
from ai_read_harness.runtime.execution import AgentExecutionFactory

from tests.harness.agent.test_react import ANSWER, Example, calls


async def execute(runtime, example, run_id="r"):
    example.runner = AgentRunner(
        graph=REACT, host=AgentExecutionFactory(runtime=runtime)
    )
    return await RunService(runtime=runtime).run(
        workflow=example,
        input=AgentInput(task="private-task"),
        options=RunOptions(run_id=run_id),
    )


async def test_observer_failure_and_mutation_cannot_change_execution_or_other_observers(
    monkeypatch,
):
    ambient = ContextVar("secret", default=None)
    seen = []
    logs = []

    class Broken:
        def observe(self, event):
            seen.append(ambient.get())
            event.__dict__["run_id"] = "tampered"
            raise ValueError("private diagnostic")

    class Log:
        def info(self, name, **fields):
            logs.append(fields)

    monkeypatch.setattr(telemetry, "logger", Log())
    memory = MemoryObserver()
    runtime = memory_runtime(observers=(Broken(), LoggingObserver(), memory))
    example = Example(calls(1, 9, "not_authorized"), ANSWER)
    token = ambient.set("private-task")
    try:
        result = await execute(runtime, example)
    finally:
        ambient.reset(token)
    assert isinstance(result, RunCompleted)
    assert result.output.answer == "done" and example.fragments == ["done"]
    events = memory.events("r")
    assert len(events) == len(seen) == len(logs)
    assert set(seen) == {None}
    assert [e.sequence for e in events] == list(range(1, len(events) + 1))
    assert all(e.attempt == 1 for e in events)
    assert logs == [e.model_dump(mode="json", exclude_none=True) for e in events]
    for secret in (
        "private-task",
        "private diagnostic",
        "not_authorized",
        "done",
        "arguments",
        "Look up",
    ):
        assert secret not in str(logs)
    types = [e.event_type for e in events]
    assert types[:2] == ["attempt_started", "agent_started"]
    assert types[-4:] == [
        "agent_finalizing",
        "agent_completed",
        "run_finalized",
        "attempt_finished",
    ]
    assert types.count("tool_started") == len(example.executed) == 2
    assert types.count("tool_completed") == types.count("tool_failed") == 1
    assert (
        types.index("turn_committing")
        < types.index("turn_committed")
        < types.index("context_started", 3)
    )
    assert [
        (e.step, e.reported_tokens) for e in events if e.event_type == "model_completed"
    ] == [(1, 10), (2, 5)]
    assert events[-3].reported_tokens == 15 and events[-3].unknown_usage_steps == 0
    assert all(
        e.elapsed_ms is not None for e in events if e.event_type.endswith("_completed")
    )


async def test_parallel_progress_is_order_independent_and_uses_current_authority():
    memory = MemoryObserver()
    runtime = memory_runtime(observers=(memory,))
    example = Example(calls(1, 2, 3), ANSWER, parallel=2)
    release = asyncio.Event()
    both = asyncio.Event()

    async def handler(call, context):
        if len([e for e in memory.events() if e.event_type == "tool_started"]) == 2:
            both.set()
        await release.wait()
        return await example.read(call, context)

    example.handler = handler
    task = asyncio.create_task(execute(runtime, example))
    try:
        await asyncio.wait_for(both.wait(), 3)
        run = await runtime.repository.get("r")
        events = memory.events()
        active = project_progress(run, reversed(events + events))
        assert active.phase is AgentPhase.EXECUTING_TOOLS and active.step == 1
        started = [e for e in active.tools if e.event_type == "tool_started"]
        assert len(started) == 2 and len({e.call_id for e in started}) == 2
        assert all(e.attempt_no == 1 for e in started)
        assert project_progress(run, events, owner_active=False).phase is None
        takeover = run.model_copy(update={"last_attempt": 2})
        assert project_progress(takeover, events).phase is None
    finally:
        release.set()
        result = await task
    assert isinstance(result, RunCompleted)
    tools = [e for e in memory.events() if e.call_id]
    assert any(e.event_type == "tool_waiting" for e in tools)
    snapshot = project_progress(run, [*reversed(tools), *events])
    assert len(snapshot.tools) == 3
    assert all(e.event_type == "tool_completed" for e in snapshot.tools)
    assert project_progress(await runtime.repository.get("r"), events).phase is None


async def test_unknown_is_not_failure_and_does_not_commit_turn():
    memory = MemoryObserver()
    result = await execute(memory_runtime(observers=(memory,)), Example(calls(8)))
    assert isinstance(result, RunFailed)
    types = [e.event_type for e in memory.events()]
    assert "tool_unknown" in types and "agent_failed" in types
    assert not {"tool_failed", "tool_completed", "turn_committed"}.intersection(types)
    assert memory.events()[-2].outcome == "failed"


async def test_stop_and_concurrent_runs_are_independent():
    memory = MemoryObserver()
    runtime = memory_runtime(observers=(memory,))
    stopped, completed = await asyncio.gather(
        execute(runtime, Example(calls(1), steps=1), "a"),
        execute(runtime, Example(ANSWER), "b"),
    )
    assert isinstance(stopped.output, AgentStopped)
    assert completed.output.answer == "done"
    for run_id in ("a", "b"):
        events = memory.events(run_id)
        assert [e.sequence for e in events] == list(range(1, len(events) + 1))
        assert not any(e.call_id for e in events)
        assert events[-2].outcome == "completed"
    assert memory.events("a")[-3].stop_reason == "AGENT_STEP_LIMIT"
    assert memory.events("b")[-3].event_type == "agent_completed"


async def test_bounded_history_and_no_late_child_events():
    memory = MemoryObserver(capacity=2)
    runtime = memory_runtime(observers=(memory,))
    release = asyncio.Event()

    class Plain:
        identity = Example.identity

        async def run(self, input, *, context):
            async def late():
                await release.wait()
                emit("agent_started")

            self.child = asyncio.create_task(late())

    workflow = Plain()
    await RunService(runtime=runtime).run(workflow=workflow, input=None)
    release.set()
    await workflow.child
    assert [e.event_type for e in memory.events()] == [
        "run_finalized",
        "attempt_finished",
    ]


async def test_model_exception_is_sanitized():
    memory = MemoryObserver()
    example = Example()

    async def fail(*args, **kwargs):
        raise RuntimeError("private-error")

    example.invoke = fail
    result = await execute(memory_runtime(observers=(memory,)), example)
    assert isinstance(result, RunFailed)
    assert "private-error" not in str(memory.events())
    assert [e.event_type for e in memory.events()][-4:] == [
        "model_failed",
        "agent_failed",
        "run_finalized",
        "attempt_finished",
    ]


async def test_model_cancellation_closes_progress_without_failure():
    memory = MemoryObserver()
    runtime = memory_runtime(observers=(memory,))
    example = Example()
    started = asyncio.Event()

    async def wait(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    example.invoke = wait
    async with asyncio.timeout(5):
        task = asyncio.create_task(execute(runtime, example))
        await started.wait()
        running = await runtime.repository.get("r")
        await RunService(runtime=runtime).cancel("r")
        result = await task
    assert result.status.value == "cancelled"
    events = memory.events()
    # The monitor can commit cancellation while the graph is still unwinding.
    (finalized,) = [e for e in events if e.event_type == "run_finalized"]
    assert events[-1].event_type == "attempt_finished"
    assert events[-1].outcome == finalized.outcome == "cancelled"
    assert finalized.sequence < events[-1].sequence
    model = next(e for e in events if e.event_type == "model_started")
    late = model.model_copy(update={"sequence": finalized.sequence + 1})
    assert project_progress(running, [model, finalized, late]).phase is None
    assert not {"model_completed", "model_failed", "agent_completed"}.intersection(
        e.event_type for e in events
    )
    assert project_progress(await runtime.repository.get("r"), events).phase is None


async def test_no_observation_when_disabled_and_nested_run_isolated():
    memory = MemoryObserver()
    parent = memory_runtime(observers=(memory,))

    class Nested:
        identity = Example.identity

        async def run(self, input, *, context):
            return await execute(memory_runtime(), Example(ANSWER), "nested")

    result = await RunService(runtime=parent).run(workflow=Nested(), input=None)
    assert result.output.output.answer == "done"
    assert [e.event_type for e in memory.events()] == [
        "attempt_started",
        "run_finalized",
        "attempt_finished",
    ]
