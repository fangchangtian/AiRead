"""Re-enter the same Run through a new Workflow and a fresh compiled graph."""

import asyncio
import multiprocessing
import os
from functools import partial

import pytest
from ai_read_harness.agent import AgentInput, AgentRunner, ModelOutcomeUnknown
from ai_read_harness.agent.checkpoint import (
    AgentCheckpointer,
    _pack,
    _Position,
    _unpack,
)
from ai_read_harness.agent.strategies.react import REACT
from ai_read_harness.assembly import postgres_runtime
from ai_read_harness.checkpoints import InvalidCheckpoint, RecoveryIncompatible
from ai_read_harness.observability import MemoryObserver
from ai_read_harness.run.models import RunOptions
from ai_read_harness.run.policy import RunPolicy
from ai_read_harness.run.result import RunCompleted, RunFailed
from ai_read_harness.run.service import RunService
from ai_read_harness.runtime import Runtime
from ai_read_harness.runtime.execution import AgentExecutionFactory
from ai_read_harness.runtime.recovery import ScopedCheckpoints
from ai_read_harness.workflows import PydanticInputCodec
from langgraph.types import Send

from tests.harness.agent.test_react import ANSWER, Example, calls


class BreakAttempt(Exception):
    pass


class Flow(Example):
    input_codec = PydanticInputCodec(AgentInput, version="1")

    def __init__(self, runtime, *responses, allow=False):
        super().__init__(*responses)
        self.allow = allow
        self.runner = AgentRunner(
            graph=REACT, host=AgentExecutionFactory(runtime=runtime)
        )

    async def run(self, input, *, context):
        try:
            return await super().run(input, context=context)
        except BreakAttempt:
            raise asyncio.CancelledError() from None

    async def resume(self, input, *, context):
        return await self.enter(
            partial(self.runner.resume, allow_regeneration=self.allow),
            input,
            context=context,
        )


async def interrupt(runtime, flow):
    with pytest.raises(asyncio.CancelledError):
        await RunService(runtime=runtime).run(
            workflow=flow, input=AgentInput(task="read"), options=RunOptions(run_id="r")
        )


@pytest.mark.parametrize("step", [-1, 0, 1, 2, 3, 4])
def test_graph_takeover(backend, monkeypatch, step):
    async def check(repo, other):
        first = Runtime(repository=repo)
        flow = Flow(first, calls(1, 2), ANSWER)
        save = AgentCheckpointer._save

        async def cut(self, p):
            await save(self, p)
            if p.step == step and not p.pending and not p.model_inflight:
                raise BreakAttempt

        with monkeypatch.context() as patch:
            patch.setattr(AgentCheckpointer, "_save", cut)
            await interrupt(first, flow)
        assert len(flow.executed) == (2 if step >= 2 else 0)
        second = Runtime(repository=other)
        resumed = Flow(second, *([calls(1, 2)] if step <= 0 else []), ANSWER)
        result = await RunService(runtime=second).resume(run_id="r", workflow=resumed)
        if resumed.error:
            raise resumed.error
        assert isinstance(result, RunCompleted)
        assert result.output.answer == "done"
        assert result.output.usage.steps == 2 and result.output.usage.total_tokens == 15
        assert len(flow.requests) + len(resumed.requests) == 2
        assert len(flow.executed) + len(resumed.executed) == 2
        assert [v for _, v in (flow if step == 4 else resumed).replies()] == [
            {"output": 1},
            {"output": 2},
        ]

    backend(check)


@pytest.mark.parametrize("allow", [False, True])
def test_unconfirmed_model(backend, allow):
    async def check(repo, other):
        first = Runtime(repository=repo)
        flow = Flow(first)

        async def disconnect(request, *, timeout_seconds, on_text):
            on_text("partial")
            raise BreakAttempt

        flow.invoke = disconnect
        await interrupt(first, flow)
        second = Runtime(repository=other)
        resumed = Flow(second, ANSWER, allow=allow)
        result = await RunService(runtime=second).resume(run_id="r", workflow=resumed)
        assert flow.fragments == ["partial"]
        if allow:
            assert isinstance(result, RunCompleted) and result.output.usage.steps == 1
            assert resumed.fragments == ["done"]
        else:
            assert isinstance(result, RunFailed) and isinstance(
                resumed.error, ModelOutcomeUnknown
            )
            assert not resumed.requests

    backend(check)


@pytest.mark.parametrize("step", [1, 2, 4])
def test_pending_writes_before_save_failure(backend, monkeypatch, step):
    async def check(repo, other):
        first = Runtime(repository=repo)
        flow = Flow(first, calls(1, 2), ANSWER)
        save = AgentCheckpointer._save

        async def cut(self, p):
            if p.step == step:
                assert self.position.pending
                raise BreakAttempt
            await save(self, p)

        with monkeypatch.context() as patch:
            patch.setattr(AgentCheckpointer, "_save", cut)
            await interrupt(first, flow)
        if step == 1:
            assert not flow.executed
        second = Runtime(repository=other)
        resumed = Flow(second, ANSWER)
        result = await RunService(runtime=second).resume(run_id="r", workflow=resumed)
        if resumed.error:
            raise resumed.error
        assert isinstance(result, RunCompleted)
        assert result.output.usage.total_tokens == 15
        assert len(flow.requests) + len(resumed.requests) == 2
        assert len(flow.executed) + len(resumed.executed) == 2

    backend(check)


async def crash_between_branches(schema, directory):
    from ai_read_harness.runtime.execution import RuntimeAgentExecution
    from ai_read_harness.storage.postgres import PostgresStore

    async with PostgresStore.connect(
        os.environ["TEST_HARNESS_POSTGRES_URL"], schema=schema
    ) as store:
        runtime = await postgres_runtime(store=store)
        flow = Flow(runtime, calls(1, 2))
        execute = RuntimeAgentExecution.execute_tool
        save = AgentCheckpointer._save

        async def gate(self, executor, request):
            if request.index == 1:
                await asyncio.Event().wait()
            return await execute(self, executor, request)

        async def crash(self, p):
            await save(self, p)
            if p.step == 1 and p.pending:
                assert len(flow.requests) == len(flow.executed) == 1
                (directory / "first").write_text(flow.executed[0].call_id)
                os._exit(73)

        RuntimeAgentExecution.execute_tool = gate
        AgentCheckpointer._save = crash
        service = RunService(runtime=runtime, policy=RunPolicy(lease_seconds=2))
        result = await service.run(
            workflow=flow,
            input=AgentInput(task="read"),
            options=RunOptions(run_id="r", timeout_seconds=60),
        )
        raise AssertionError(result)


def child(schema, directory):
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(crash_between_branches(schema, directory))


def test_graph_process_takeover(database, tmp_path):
    async def check(store, dsn):
        await store.migrate()
        proc = multiprocessing.get_context("spawn").Process(
            target=child, args=(store.schema, tmp_path)
        )
        proc.start()
        try:
            await asyncio.to_thread(proc.join, 30)
            assert proc.exitcode == 73
        finally:
            if proc.is_alive():
                proc.kill()
                proc.join()
            proc.close()
        await asyncio.sleep(2.1)
        runtime = await postgres_runtime(store=store)
        resumed = Flow(runtime, ANSWER)
        result = await RunService(runtime=runtime).resume(run_id="r", workflow=resumed)
        if resumed.error:
            raise resumed.error
        assert (
            isinstance(result, RunCompleted) and result.output.usage.total_tokens == 15
        )
        assert len(resumed.requests) == len(resumed.executed) == 1
        assert resumed.executed[0].arguments == {"key": 2}
        assert resumed.executed[0].call_id != (tmp_path / "first").read_text()
        assert [v for _, v in resumed.replies()] == [{"output": 1}, {"output": 2}]

    database(check)


@pytest.mark.parametrize(
    "change", ["send", "duplicate", "version", "missing_route", "bad_json"]
)
def test_no_fallback_or_dispatch(backend, monkeypatch, change):
    async def check(repo, other):
        first = Runtime(repository=repo)
        flow = Flow(first, calls(1, 2))
        commit = ScopedCheckpoints.commit

        async def cut(self, *, payload, **kwargs):
            p = _Position.model_validate_json(payload.data)
            if p.step != 1:
                return await commit(self, payload=payload, **kwargs)
            values = _unpack(p.channel_values)
            sends = values["__pregel_tasks"]
            if change == "send":
                sends[0] = Send("tool", {**sends[0].arg, "index": False})
            elif change == "duplicate":
                sends.append(sends[0])
            elif change == "missing_route":
                sends.clear()
            changed = p.model_copy(update={"channel_values": _pack(values)})
            data = changed.model_dump_json().encode()
            bad = payload.model_copy(
                update={
                    "data": b"{" if change == "bad_json" else data,
                    "version": "2" if change == "version" else "1",
                }
            )
            await commit(self, payload=bad, **kwargs)
            raise BreakAttempt

        with monkeypatch.context() as patch:
            patch.setattr(ScopedCheckpoints, "commit", cut)
            await interrupt(first, flow)
        second = Runtime(repository=other)
        resumed = Flow(second, ANSWER, allow=True)
        result = await RunService(runtime=second).resume(run_id="r", workflow=resumed)
        assert isinstance(result, RunFailed)
        assert isinstance(
            resumed.error,
            RecoveryIncompatible if change == "version" else InvalidCheckpoint,
        )
        assert not flow.executed and not resumed.requests and not resumed.executed

    backend(check)


def test_settled_tool_without_graph_write(backend, monkeypatch):
    async def check(repo, other):
        memory = MemoryObserver()
        first = Runtime(repository=repo, observers=(memory,))
        flow = Flow(first, calls(1))
        save = AgentCheckpointer._save

        async def cut(self, p):
            if p.step == 2:
                raise BreakAttempt
            await save(self, p)

        async def drop_writes(*args, **kwargs):
            pass

        with monkeypatch.context() as patch:
            patch.setattr(AgentCheckpointer, "_save", cut)
            patch.setattr(AgentCheckpointer, "aput_writes", drop_writes)
            await interrupt(first, flow)
        assert memory.events()[-1].outcome == "interrupted"
        assert not any(
            e.event_type in ("turn_committed", "run_finalized") for e in memory.events()
        )
        second = Runtime(repository=other, observers=(memory,))
        resumed = Flow(second, ANSWER)
        result = await RunService(runtime=second).resume(run_id="r", workflow=resumed)
        if resumed.error:
            raise resumed.error
        assert isinstance(result, RunCompleted)
        assert len(flow.executed) == 1 and not resumed.executed
        events = memory.events("r")
        restored = [e for e in events if e.attempt == 2]
        assert restored[0].sequence == 1
        assert [e.event_type for e in restored[:3]] == [
            "attempt_started",
            "agent_restoring",
            "agent_restored",
        ]
        assert [e.event_type for e in restored if e.call_id] == ["tool_reused"]
        started, reused = [
            e for e in events if e.event_type in ("tool_started", "tool_reused")
        ]
        assert (
            started.call_id == reused.call_id
            and started.attempt_no == reused.attempt_no == 1
        )
        assert [e.step for e in events if e.event_type == "model_started"] == [1, 2]
        assert [e.step for e in events if e.event_type == "turn_committed"] == [1]
        assert result.output.usage.total_tokens == 15 and resumed.replies() == [
            ("p0", {"output": 1})
        ]

    backend(check)
