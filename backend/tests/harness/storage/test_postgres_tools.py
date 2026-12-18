import asyncio
from contextlib import asynccontextmanager

import pytest

pytest.importorskip("psycopg")
pytest.importorskip("psycopg_pool")

from psycopg import OperationalError, sql

from ai_read_harness.agent.config import AgentConfig, AgentLimits
from ai_read_harness.agent.execution import ToolExecutionRequest
from ai_read_harness.assembly import postgres_runtime
from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.models import ModelSettings
from ai_read_harness.run.exceptions import RunRepositoryUnavailable
from ai_read_harness.run.models import RunOptions
from ai_read_harness.run.service import RunService
from ai_read_harness.runtime.execution import AgentExecutionFactory
from ai_read_harness.tools import (
    ToolBinding,
    ToolCallRejected,
    ToolEffect,
    ToolExecutor,
    ToolRegistry,
    ToolExecutionIntent,
    ToolExecutionStatus,
)
from ai_read_harness.tools.exceptions import ToolClaimUnconfirmed

IDENTITY = WorkflowIdentity(name="tools", version="1")
CONFIG = AgentConfig(
    name="tools",
    instructions="test",
    model_settings=ModelSettings(model="x", max_output_tokens=20),
    limits=AgentLimits(max_steps=3, max_parallel_tools=2),
    allowed_tools=("test__read",),
    model_timeout_seconds=10,
    default_tool_timeout_seconds=2,
)


@pytest.mark.parametrize("lost", ["claim", "settle", None])
def test_tool_dispatch_and_commit_confirmation(database, monkeypatch, lost):
    async def check(store, dsn):
        await store.migrate()
        runtime = await postgres_runtime(store=store)
        service = RunService(runtime=runtime)
        transaction = store.transaction
        calls = 0
        injected = False

        @asynccontextmanager
        async def interrupted():
            nonlocal injected
            async with transaction() as cur:
                yield cur
                statement = cur.statusmessage
            # Only inject during the dedicated tool operation below.
            if (
                not injected
                and lost
                and (
                    (lost == "claim" and statement == "INSERT 0 1")
                    or (lost == "settle" and statement == "UPDATE 1" and calls)
                )
            ):
                injected = True
                raise OperationalError("test: tool commit acknowledgement lost")

        async def read(call, context):
            nonlocal calls
            calls += 1
            return {"value": False}

        class Work:
            identity = IDENTITY

            async def run(self, input, *, context):
                handle = await AgentExecutionFactory(runtime=runtime).create(
                    context=context, config=CONFIG
                )
                request = ToolExecutionRequest(
                    decision_id="d", step=1, index=0, name="test__read", arguments={}
                )

                def executor(effect):
                    registry = ToolRegistry()
                    registry.register(
                        ToolBinding(
                            source="test",
                            name="read",
                            description="read",
                            input_schema={"type": "object"},
                            handler=read,
                            effect=effect,
                        )
                    )
                    return ToolExecutor(
                        registry.view(
                            handle.context, allowed_names=CONFIG.allowed_tools
                        ),
                        default_timeout_seconds=2,
                    )

                for effect in [ToolEffect.MUTATING, ToolEffect.UNKNOWN]:
                    with pytest.raises(ToolCallRejected) as denied:
                        await handle.execute_tool(executor(effect), request)
                    assert denied.value.code == "TOOL_EFFECT_DENIED"
                tool = executor(ToolEffect.READ_ONLY)
                repo = handle._tool_repository
                assert not await repo.list_unresolved()
                # Register before fault injection to target the attempt insert.
                await repo.register(
                    ToolExecutionIntent(
                        run_id="r",
                        call_id=request.call_id("r"),
                        decision_id="d",
                        step=1,
                        index=0,
                        tool_name=request.name,
                        arguments={},
                        idempotency_key=request.call_id("r"),
                    )
                )
                monkeypatch.setattr(store, "transaction", interrupted)
                first = await handle.execute_tool(tool, request)
                assert first == await handle.execute_tool(tool, request)
                assert len(await repo.list_attempts(request.call_id("r"))) == 1
                return first.output

        operation = service.run(
            workflow=Work(), input=None, options=RunOptions(run_id="r")
        )
        if lost == "claim":
            with pytest.raises(ToolClaimUnconfirmed):
                await asyncio.wait_for(operation, 5)
            assert calls == 0
            successor = await runtime.repository.acquire(run_id="r")
            repo = await runtime.repository.bind_tools(
                successor.ownership, max_parallel_tools=2
            )
            (unresolved,) = await repo.list_unresolved()
            assert unresolved.record.status is ToolExecutionStatus.RUNNING
            assert (
                await repo.mark_lost(unresolved)
            ).record.status is ToolExecutionStatus.UNKNOWN
        else:
            result = await asyncio.wait_for(operation, 5)
            assert result.output == {"value": False}
            assert calls == 1
        assert injected is (lost is not None)

    database(check)


def test_claim_rollback_leaves_no_partial_attempt(database):
    async def check(store, dsn):
        await store.migrate()
        repo = (await postgres_runtime(store=store)).repository
        await repo.create(run_id="r", workflow=IDENTITY, effective_timeout_seconds=30)
        owner = (await repo.acquire(run_id="r")).ownership
        tools = await repo.bind_tools(owner, max_parallel_tools=1)
        pending = await tools.register(
            ToolExecutionIntent(
                run_id="r",
                call_id="c",
                tool_name="test__read",
                arguments={},
                idempotency_key="c",
            )
        )
        async with store.transaction() as cur:
            await cur.execute(
                sql.SQL(
                    "ALTER TABLE {} ADD CONSTRAINT block_insert CHECK (attempt_no > 1)"
                ).format(sql.Identifier(store.schema, "tool_execution_attempts"))
            )
        with pytest.raises(RunRepositoryUnavailable):
            await tools.claim(pending)
        assert await tools.get("c") == pending
        assert not await tools.list_attempts("c")

    database(check)
