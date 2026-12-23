"""PostgreSQL takeover across independent interpreters, without graceful release."""

import asyncio
import json
import multiprocessing
import os
from uuid import uuid4

import pytest

from ai_read_harness.agent.config import AgentConfig, AgentLimits
from ai_read_harness.agent.execution import ToolExecutionRequest
from ai_read_harness.agent.identity import build_input_identity
from ai_read_harness.agent.input import AgentInput
from ai_read_harness.assembly import postgres_runtime
from ai_read_harness.checkpoints import (
    CheckpointPayload,
    RecoveryIncompatible,
    WorkflowIdentity,
)
from ai_read_harness.context import ContextPipeline
from ai_read_harness.context.recovery import (
    MaterialKey,
    MaterialRecoveryMode,
    MaterialSnapshot,
    digest,
)
from ai_read_harness.models import ModelBehavior, ModelCapabilities, ModelSettings
from ai_read_harness.run.attempt import RunAttemptOutcome
from ai_read_harness.run.exceptions import RunOwnershipLost
from ai_read_harness.run.lifecycle import RunStatus
from ai_read_harness.run.models import RunOptions
from ai_read_harness.run.policy import RunPolicy
from ai_read_harness.run.result import RunCompleted, RunFailed
from ai_read_harness.run.service import RunService
from ai_read_harness.runtime.execution import AgentExecutionFactory
from ai_read_harness.runtime.recovery import RecoveryFactory
from ai_read_harness.tools import (
    ToolBinding,
    ToolEffect,
    ToolExecutionStatus,
    ToolExecutor,
    ToolRegistry,
    ToolResolution,
)
from ai_read_harness.workflows import PydanticInputCodec

CRASH = 73
LEASE = 3.0


async def save(handle, data, revision=None):
    return await handle.commit(
        commit_id=uuid4(),
        expected_revision=revision,
        payload=CheckpointPayload(format="json", version="1", data=data),
    )


class Reader:
    identity = WorkflowIdentity(name="reader", version="1")
    input_codec = PydanticInputCodec(AgentInput, version="1")

    def __init__(self, runtime, directory, scenario):
        self.recovery = RecoveryFactory(runtime=runtime)
        self.execution = AgentExecutionFactory(runtime=runtime)
        self.directory = directory
        self.scenario = scenario
        self.denied = False

    async def read(self, call, context):
        # External test receipt. Close before exit, record every dispatch.
        with (self.directory / "calls").open("a", encoding="utf8") as f:
            print(json.dumps([call.call_id, context.attempt]), file=f)
        if self.scenario == "inflight" and context.attempt == 1:
            os._exit(CRASH)
        return {"source": context.attempt}

    async def prepare(self, context, input):
        run = context.run_context
        registry = ToolRegistry()
        registry.register(
            ToolBinding(
                source="book",
                name="read",
                description="read",
                handler=self.read,
                input_schema={"type": "object"},
                effect=ToolEffect.READ_ONLY,
            )
        )
        changed = run.attempt > 1 and self.scenario == "changed"
        revoked = run.attempt > 1 and self.scenario == "revoked"
        config = AgentConfig(
            name="reader",
            instructions="changed" if changed else "read",
            allowed_tools=() if revoked else ("book__read",),
            model_settings=ModelSettings(model="m", max_output_tokens=12),
            limits=AgentLimits(max_steps=3),
            model_timeout_seconds=15,
            default_tool_timeout_seconds=8,
        )
        view = registry.view(run, allowed_names=config.allowed_tools)
        identity = build_input_identity(
            input=input,
            config=config,
            view=view,
            context_builder=ContextPipeline(),
            graph_name="test",
            graph_version="1",
            behavior=ModelBehavior(
                provider="local",
                behavior_version="1",
                counting_version="1",
                generation={},
            ),
            capabilities=ModelCapabilities(context_window=500, supports_tools=True),
            resource_scope={"resource": "book"},
        )
        try:
            bound = await self.recovery.prepare_agent(
                context=context, config=config, identity=identity
            )
        except RecoveryIncompatible:
            self.denied = True
            raise
        execution = await self.execution.create(context=context, config=config)
        return bound, execution, ToolExecutor(view, default_timeout_seconds=8)

    async def run(self, input, *, context):
        assert context.run_context.attempt == 1
        wf = await self.recovery.workflow_checkpoints(context=context)
        await save(wf, b'"inside-agent"')
        bound, handle, tool = await self.prepare(context, input)
        data = {"page": uuid4().hex}
        key = MaterialKey(
            run_id="r",
            model_step=1,
            provider_name="page",
            provider_input_fingerprint="book",
        )
        await bound.materials.commit(
            MaterialSnapshot.create(
                key=key,
                mode=MaterialRecoveryMode.SNAPSHOT,
                provider_version="1",
                payload=data,
                content_digest=digest(data),
            )
        )
        decision = ToolExecutionRequest(
            decision_id=uuid4().hex, step=1, index=0, name="book__read", arguments={}
        )
        await save(
            bound.checkpoints,
            json.dumps(
                {
                    "decision": decision.model_dump(mode="json"),
                    "key": key.model_dump(mode="json"),
                }
            ).encode(),
        )
        (self.directory / "expected").write_text(
            json.dumps([input.task, data, decision.call_id("r")]), encoding="utf8"
        )
        result = await handle.execute_tool(tool, decision)
        assert result.output == {"source": 1}
        os._exit(CRASH)

    async def resume(self, input, *, context):
        assert context.run_context.attempt == 2
        wf = await self.recovery.workflow_checkpoints(context=context)
        position = await wf.load()
        assert position.attempt == 1 and position.payload.data == b'"inside-agent"'
        bound, handle, tool = await self.prepare(context, input)
        head = await bound.checkpoints.load()
        assert head.attempt == 1 and head.ref.revision == 1
        pending = json.loads(head.payload.data)
        marker = await bound.materials.load(MaterialKey.model_validate(pending["key"]))
        decision = ToolExecutionRequest.model_validate(pending["decision"])
        result = await handle.execute_tool(tool, decision)
        assert result.output == {"source": 1}
        advanced = await save(bound.checkpoints, b'"done"', head.ref.revision)
        assert advanced.revision == 2 and (await wf.load()).ref == position.ref
        return [input.task, marker.payload, decision.call_id("r")]


async def worker(schema, directory, scenario, first):
    from ai_read_harness.storage.postgres import PostgresStore

    checks = []

    async def verify(item):
        checks.append(item.record.call_id)
        assert item.latest.run_attempt == 1
        assert item.record.status is ToolExecutionStatus.UNKNOWN
        receipt = json.loads((directory / "calls").read_text(encoding="utf8"))
        assert receipt == [item.record.call_id, 1]
        return ToolResolution(
            attempt_id=item.latest.attempt_id,
            outcome=ToolExecutionStatus.SUCCEEDED,
            result={"source": 1},
        )

    async with PostgresStore.connect(
        os.environ["TEST_HARNESS_POSTGRES_URL"], schema=schema, tool_verifier=verify
    ) as store:
        runtime = await postgres_runtime(store=store)
        service = RunService(runtime=runtime, policy=RunPolicy(lease_seconds=LEASE))
        flow = Reader(runtime, directory, scenario)
        if first:
            result = await service.run(
                workflow=flow,
                input=AgentInput(task=uuid4().hex),
                options=RunOptions(run_id="r", timeout_seconds=60),
            )
            raise AssertionError(f"Did not reach crash point: {result}")
        result = await service.resume(run_id="r", workflow=flow)
        if scenario in ("revoked", "changed"):
            assert isinstance(result, RunFailed) and flow.denied
            assert not checks
        else:
            assert isinstance(result, RunCompleted)
            assert checks == ([result.output[2]] if scenario == "inflight" else [])
            (directory / "actual").write_text(
                json.dumps(result.output), encoding="utf8"
            )


def child(*args):
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(worker(*args))


def launch(schema, directory, scenario, first):
    process = multiprocessing.get_context("spawn").Process(
        target=child, args=(schema, directory, scenario, first)
    )
    process.start()
    try:
        process.join(timeout=25)
        assert process.exitcode == (CRASH if first else 0)
    finally:
        if process.is_alive():
            process.kill()
            process.join()
        process.close()


async def tool_facts(store):
    from psycopg import sql

    async with store.transaction() as cur:
        await cur.execute(
            sql.SQL(
                "SELECT t.status, a.status, a.run_attempt, a.attempt_id "
                "FROM {} t JOIN {} a USING (execution_id, run_id) WHERE t.run_id='r'"
            ).format(
                sql.Identifier(store.schema, "tool_executions"),
                sql.Identifier(store.schema, "tool_execution_attempts"),
            )
        )
        (row,) = await cur.fetchall()
        return row


@pytest.mark.parametrize("scenario", ["settled", "inflight", "revoked", "changed"])
def test_process_takeover(database, tmp_path, scenario):
    async def check(store, dsn):
        from psycopg import sql

        await store.migrate()
        runtime = await postgres_runtime(store=store)
        repo = runtime.repository
        args = (store.schema, tmp_path, scenario)
        await asyncio.to_thread(launch, *args, True)
        before = await repo.get("r")
        assert before.status is RunStatus.RUNNING and before.deadline_at is not None
        service = RunService(runtime=runtime)
        with pytest.raises(RunOwnershipLost, match="already_owned"):
            await service.resume(
                run_id="r", workflow=Reader(runtime, tmp_path, scenario)
            )
        (original,) = await repo.list_attempts("r")
        assert original.outcome is None
        async with store.transaction() as cur:
            await cur.execute(
                sql.SQL(
                    "SELECT EXTRACT(EPOCH FROM lease_until - clock_timestamp()) FROM {} "
                    "WHERE run_id='r' AND attempt=1"
                ).format(sql.Identifier(store.schema, "run_attempts"))
            )
            (seconds,) = await cur.fetchone()
        logical, historical, owner, attempt_id = await tool_facts(store)
        assert owner == 1
        assert (
            logical
            == historical
            == ("running" if scenario == "inflight" else "succeeded")
        )
        await asyncio.sleep(max(0, float(seconds)))
        await asyncio.to_thread(launch, *args, False)
        after = await repo.get("r")
        assert (
            after.started_at == before.started_at
            and after.deadline_at == before.deadline_at
        )
        assert after.last_attempt == 2
        assert await tool_facts(store) == (
            "succeeded",
            "unknown" if scenario == "inflight" else "succeeded",
            1,
            attempt_id,
        )
        first, second = await repo.list_attempts("r")
        assert first.outcome is RunAttemptOutcome.OWNERSHIP_LOST
        assert second.outcome is RunAttemptOutcome.FINISHED
        expected = json.loads((tmp_path / "expected").read_text(encoding="utf8"))
        assert json.loads((tmp_path / "calls").read_text(encoding="utf8")) == [
            expected[2],
            1,
        ]
        if scenario in ("revoked", "changed"):
            assert after.status is RunStatus.FAILED
        else:
            assert after.status is RunStatus.COMPLETED
            assert (
                json.loads((tmp_path / "actual").read_text(encoding="utf8")) == expected
            )

    database(check)
