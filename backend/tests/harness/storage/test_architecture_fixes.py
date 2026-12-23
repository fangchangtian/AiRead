"""Regression cases for the pre-integration Harness review."""

import asyncio
from dataclasses import dataclass, replace

import pytest

from ai_read_harness.agent.checkpoint import (
    AgentCheckpointer,
    _Position,
    _unpack,
    _pack,
)
from ai_read_harness.agent import PolicyIdentity
from ai_read_harness.agent.state import AgentState, dump_state
from ai_read_harness.checkpoints import InvalidCheckpoint, RecoveryIncompatible
from ai_read_harness.context import ContextPipeline
from ai_read_harness.exceptions import ConfigurationError
from ai_read_harness.run.result import RunCompleted, RunFailed
from ai_read_harness.run.service import RunService
from ai_read_harness.runtime import Runtime
from ai_read_harness.runtime.recovery import ScopedCheckpoints
from ai_read_harness.tools import ToolEffect, ToolCallRejected
from tests.harness.storage.test_graph_recovery import (
    Flow,
    BreakAttempt,
    ANSWER,
    calls,
    interrupt,
    AgentInput,
)
from tests.harness.test_tool_executor import binding, make_executor, prepare


@dataclass(frozen=True)
class Check:
    name: str
    version: str = "1"
    level: int = 1

    @property
    def identity(self):
        return PolicyIdentity(
            name=self.name, version=self.version, configuration={"level": self.level}
        )

    async def check(self, context, request):
        pass


@pytest.mark.parametrize(
    "change", ["remove", "add", "reverse", "version", "settings", "same"]
)
def test_model_check_identity(backend, monkeypatch, change):
    async def check(repo, other):
        rt = Runtime(repository=repo)
        flow = Flow(rt, ANSWER)
        x, y = Check("x"), Check("y")
        flow.checks = (x, y)
        save = AgentCheckpointer._save

        async def cut(self, p):
            await save(self, p)
            if p.step == 0:
                raise BreakAttempt

        with monkeypatch.context() as patch:
            patch.setattr(AgentCheckpointer, "_save", cut)
            await interrupt(rt, flow)
        assert not flow.requests
        second = Runtime(repository=other)
        resumed = Flow(second, ANSWER)
        resumed.checks = {
            "remove": (),
            "add": (x, y, Check("z")),
            "reverse": (y, x),
            "version": (replace(x, version="2"), y),
            "settings": (x, replace(y, level=2)),
            "same": (Check("x"), Check("y")),
        }[change]
        result = await RunService(runtime=second).resume(run_id="r", workflow=resumed)
        if change == "same":
            assert isinstance(result, RunCompleted) and len(resumed.requests) == 1
        else:
            assert isinstance(result, RunFailed)
            assert isinstance(resumed.error, RecoveryIncompatible)
            assert not resumed.requests and not resumed.executed

    backend(check)


@pytest.mark.parametrize("stage", ["builder", "check", "checkpoint"])
def test_dispatch_uses_private_request(backend, monkeypatch, stage):
    async def check(repo, other):
        rt = Runtime(repository=repo)
        flow = Flow(rt, ANSWER)
        original = ContextPipeline.build
        begin = AgentCheckpointer.begin_model
        held = []

        async def retain(self, *args, **kwargs):
            prepared = await original(self, *args, **kwargs)
            held.append(prepared.request)
            if stage == "builder":
                asyncio.get_running_loop().call_soon(
                    prepared.request.tools[0].input_schema.clear
                )
            return prepared

        class Observe(Check):
            async def check(self, context, request):
                assert request.tools[0].input_schema["required"] == ["key"]
                request.tools[0].input_schema.clear()
                if stage == "check":
                    held[0].tools[0].input_schema.clear()

        async def begin_model(self):
            if stage == "checkpoint":
                held[0].tools[0].input_schema.clear()
            await begin(self)

        monkeypatch.setattr(ContextPipeline, "build", retain)
        monkeypatch.setattr(AgentCheckpointer, "begin_model", begin_model)
        flow.checks = (Observe("guard"),)
        result = await RunService(runtime=rt).run(
            workflow=flow, input=AgentInput(task="test")
        )
        assert isinstance(result, RunCompleted)
        assert flow.requests[0].tools[0].input_schema["required"] == ["key"]
        assert held[0].tools[0].input_schema == {}

    backend(check)


@pytest.mark.parametrize("effect", [ToolEffect.UNKNOWN, ToolEffect.MUTATING])
async def test_direct_executor_refuses_unsafe_effect(effect):
    seen = []

    async def handler(call, context):
        seen.append(call)

    executor = make_executor(binding(handler, effect=effect))
    with pytest.raises(ToolCallRejected) as exc:
        await executor.execute(prepare(executor))
    assert exc.value.code == "TOOL_EFFECT_DENIED"
    assert seen == []


async def drop_tool(repo, call_id):
    store = repo._store
    if hasattr(store, "_tools"):
        del store._tools["r"].calls[call_id]
    else:
        from psycopg import sql

        async with store.transaction() as cur:
            for name in ("tool_execution_attempts", "tool_executions"):
                await cur.execute(
                    sql.SQL("DELETE FROM {} WHERE run_id=%s").format(
                        sql.Identifier(store.schema, name)
                    ),
                    ("r",),
                )
                assert cur.rowcount == 1


@pytest.mark.parametrize(
    "change", ["missing", "payload", "args", "budget", "unknown", "exact", "mixed"]
)
@pytest.mark.parametrize("legacy", [False, True])
def test_recheck_terminal_evidence(backend, monkeypatch, change, legacy):
    async def check(repo, other):
        first, second = Runtime(repository=repo), Runtime(repository=other)
        response = (
            calls(1, 9, -1, "catalog__write", "absent__tool", "catalog__unknown")
            if change == "mixed"
            else calls(1)
        )
        flow = Flow(first, response, ANSWER)
        resumed = Flow(second)
        limits = flow.config.limits.model_copy(update={"max_total_tokens": 200})
        resumed.config = flow.config = flow.config.model_copy(update={"limits": limits})
        commit = ScopedCheckpoints.commit

        async def cut(self, *, payload, **kwargs):
            p = _Position.model_validate_json(payload.data)
            if p.step != 4:
                return await commit(self, payload=payload, **kwargs)
            values = _unpack(p.channel_values)
            if change == "budget":
                values["reported_tokens"] = 201
            elif change == "exact":
                values["reported_tokens"] = 200
            elif change == "unknown":
                values["unknown_usage_steps"] = 1
            elif change == "payload":
                values["committed_turns"][0].results[0].payload["output"] = True
            elif change == "args":
                values["committed_turns"][0].results[0].arguments["key"] = 2
            if legacy:
                data = dump_state({k: values[k] for k in AgentState.__annotations__})
                payload = payload.model_copy(
                    update={"format": "agent-state", "version": "3", "data": data}
                )
            else:
                changed = p.model_copy(update={"channel_values": _pack(values)})
                payload = payload.model_copy(
                    update={"data": changed.model_dump_json().encode()}
                )
            await commit(self, payload=payload, **kwargs)
            raise BreakAttempt

        with monkeypatch.context() as patch:
            patch.setattr(ScopedCheckpoints, "commit", cut)
            await interrupt(first, flow)
        if change == "missing":
            await drop_tool(repo, flow.executed[0].call_id)
        result = await RunService(runtime=second).resume(run_id="r", workflow=resumed)
        if change in ("mixed", "exact"):
            assert isinstance(result, RunCompleted) and result.output.answer == "done"
        else:
            assert isinstance(result, RunFailed)
            assert isinstance(resumed.error, InvalidCheckpoint)
        assert not resumed.requests and not resumed.executed

    backend(check)


def test_unversioned_check_rejected_before_graph(backend):
    async def check(repo, other):
        rt = Runtime(repository=repo)
        flow = Flow(rt, ANSWER)

        class Unversioned:
            async def check(self, context, request):
                pytest.fail("Unversioned checks must not execute")

        flow.checks = (Unversioned(),)
        result = await RunService(runtime=rt).run(
            workflow=flow, input=AgentInput(task="read")
        )
        assert isinstance(result, RunFailed)
        assert isinstance(flow.error, ConfigurationError)
        assert not flow.requests

    backend(check)


@pytest.mark.parametrize("stage", ["pending", "turn", "committed"])
def test_missing_tool_stops_before_replaying_feedback(backend, monkeypatch, stage):
    async def check(repo, other):
        first = Runtime(repository=repo)
        flow = Flow(first, calls(1), ANSWER)
        save = AgentCheckpointer._save

        async def cut(self, p):
            # Interrupt the synchronous save, not the background branch writer.
            # Otherwise LangGraph may already incorporate the branch in a later head.
            if stage == "pending" and p.step == 2:
                assert self.position.step == 1 and self.position.pending
                raise BreakAttempt
            await save(self, p)
            if (stage == "turn" and p.step == 2) or (
                stage == "committed" and p.step == 3
            ):
                raise BreakAttempt

        with monkeypatch.context() as patch:
            patch.setattr(AgentCheckpointer, "_save", cut)
            await interrupt(first, flow)
        assert len(flow.requests) == len(flow.executed) == 1
        await drop_tool(repo, flow.executed[0].call_id)
        second = Runtime(repository=other)
        resumed = Flow(second, ANSWER)
        result = await RunService(runtime=second).resume(run_id="r", workflow=resumed)
        assert isinstance(result, RunFailed) and isinstance(
            resumed.error, InvalidCheckpoint
        )
        assert not resumed.requests and not resumed.executed

    backend(check)


def test_many_short_branches_checkpoint_volume(monkeypatch):
    from ai_read_harness.assembly import memory_runtime

    sizes = []
    commit = ScopedCheckpoints.commit

    async def measure(self, *, payload, **kwargs):
        sizes.append(len(payload.data))
        return await commit(self, payload=payload, **kwargs)

    async def run():
        rt = memory_runtime()
        n = 32
        flow = Flow(rt, calls(*([1] * n)), ANSWER)
        result = await RunService(runtime=rt).run(
            workflow=flow, input=AgentInput(task="read")
        )
        assert isinstance(result, RunCompleted)
        assert len(flow.executed) == len(flow.replies()) == n
        # Per-fixture regression guard, not a limit on production tool output.
        assert len(sizes) <= n + 10 and sum(sizes) < 700_000

    monkeypatch.setattr(ScopedCheckpoints, "commit", measure)
    asyncio.run(run())
