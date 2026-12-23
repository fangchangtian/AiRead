import asyncio
from uuid import uuid4

import pytest

from ai_read_harness.agent.config import AgentConfig, AgentLimits
from ai_read_harness.agent.execution import ToolExecutionRequest
from ai_read_harness.models import ModelSettings
from ai_read_harness.run.models import RunOptions
from ai_read_harness.run.service import RunService
from ai_read_harness.runtime import Runtime
from ai_read_harness.runtime.execution import AgentExecutionFactory
from ai_read_harness.workflows import PydanticInputCodec
from ai_read_harness.workflows.inputs import EncodedWorkflowInput
from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.contracts import same_contracts
from ai_read_harness.run.exceptions import (
    InvalidRunTransition,
    RunOwnershipLost,
    RunCancellationRequested,
)
from ai_read_harness.run.operations import WorkflowSucceeded
from ai_read_harness.storage.memory import InMemoryRunRepository, MemoryStore
from ai_read_harness.tools import (
    RetryPolicy,
    ToolBinding,
    ToolEffect,
    ToolExecutor,
    ToolRegistry,
    ToolAttemptOutcome,
    ToolAttemptStatus as Attempt,
    ToolExecutionConflict,
    ToolExecutionIntent,
    ToolExecutionStatus as Status,
    ToolOutcomeUnknown,
    ToolResolution,
)

SUCCESS = ToolAttemptOutcome(status=Attempt.SUCCEEDED)
TIMEOUT = ToolAttemptOutcome(status=Attempt.TIMED_OUT, error_code="TIMEOUT")


@pytest.fixture(params=["memory", "postgres"])
def backend(request):
    if request.param == "memory":

        def execute(check, verify=None):
            store = MemoryStore(tool_verifier=verify)
            asyncio.run(
                check(
                    InMemoryRunRepository(store),
                    InMemoryRunRepository(store),
                    store.management_repository(),
                )
            )
    else:
        database = request.getfixturevalue("database")

        def execute(check, verify=None):
            async def case(store, dsn):
                from ai_read_harness.storage.postgres import (
                    PostgresRunRepository,
                    PostgresStore,
                )

                await store.migrate()
                async with PostgresStore.connect(
                    dsn, schema=store.schema, tool_verifier=verify
                ) as other:
                    await check(
                        PostgresRunRepository(store),
                        PostgresRunRepository(other),
                        other.management_repository(),
                    )

            database(case)

    return execute


def intent(key="a", run_id="r"):
    return ToolExecutionIntent(
        run_id=run_id,
        call_id=key,
        tool_name="demo__read",
        arguments={"values": [False, 0, 1.0, 1e22, -0.0, "中文"]},
        idempotency_key=key,
        retry_policy=RetryPolicy.VERIFY_FIRST,
    )


async def start(runs, limit=1, run_id="r"):
    await runs.create(
        run_id=run_id,
        workflow=WorkflowIdentity(name="test", version="1"),
        effective_timeout_seconds=60,
    )
    owner = (await runs.acquire(run_id=run_id)).ownership
    return owner, await runs.bind_tools(owner, max_parallel_tools=limit)


def test_concurrent_registration_intent_and_replay(backend):
    async def check(runs, other, manager):
        owner, a = await start(runs)
        b = await other.bind_tools(owner, max_parallel_tools=1)
        pending = await asyncio.gather(
            *(repo.register(intent()) for repo in [a, b] * 4)
        )
        assert len({p.record.execution_id for p in pending}) == 1
        bad = intent()
        bad.arguments["values"][0] = 0
        with pytest.raises(ToolExecutionConflict):
            await b.register(bad)
        with pytest.raises(ToolExecutionConflict):
            await b.register(
                intent().model_copy(update={"idempotency_key": "different"})
            )
        claims = await asyncio.gather(
            *(repo.claim(pending[0]) for repo in [a, b] * 4), return_exceptions=True
        )
        assert sum(isinstance(c, ToolExecutionConflict) for c in claims) == 7
        active = await a.get("a")
        done = await b.settle(active, SUCCESS)
        assert done.record.status is Status.SUCCEEDED and done.record.result is None
        await runs.release(owner)
        successor = (await other.acquire(run_id="r")).ownership
        new = await other.bind_tools(successor, max_parallel_tools=1)
        assert same_contracts([await new.register(intent())], [done])
        assert len(await new.list_attempts("a")) == 1
        _, isolated = await start(other, run_id="other")
        assert (
            await isolated.register(intent(run_id="other"))
        ).record.execution_id != done.record.execution_id

    backend(check)


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_running_and_unknown_share_atomic_capacity(backend, limit):
    async def check(runs, other, manager):
        owner, a = await start(runs, limit)
        b = await other.bind_tools(owner, max_parallel_tools=limit)
        pending = [await a.register(intent(str(i))) for i in range(8)]
        claims = await asyncio.gather(
            *(repo.claim(p) for repo, p in zip([a, b] * 4, pending))
        )
        active = [c for c in claims if c is not None]
        assert len(active) == limit
        waiting = pending[claims.index(None)]
        unknown = await b.settle(active[0], TIMEOUT)
        assert await a.claim(waiting) is None
        assert not await a.list_attempts(waiting.record.call_id)
        with pytest.raises(ToolOutcomeUnknown):
            await a.reconcile(unknown)
        assert (await b.cancel_waiting(waiting)).record.status is Status.CANCELLED
        assert len(await a.list_unresolved()) == 7
        await runs.request_cancel("r")
        with pytest.raises(RunCancellationRequested):
            await b.register(intent("late"))

    backend(check)


def test_takeover_preserves_history_and_rechecks_evidence(backend):
    async def verify(snapshot):
        assert await repo.get("a") == snapshot
        return ToolResolution(
            attempt_id=snapshot.latest.attempt_id, outcome=Status.RETRYING
        )

    repo = None

    async def check(runs, other, manager):
        nonlocal repo
        owner, a = await start(runs)
        first = await a.claim(await a.register(intent()))
        await runs.release(owner)
        successor = (await other.acquire(run_id="r")).ownership
        with pytest.raises(ToolExecutionConflict):
            await other.bind_tools(successor, max_parallel_tools=3)
        repo = await other.bind_tools(successor, max_parallel_tools=1)
        with pytest.raises(RunOwnershipLost):
            await a.settle(first, SUCCESS)
        with pytest.raises(ToolExecutionConflict):
            await repo.settle(first, SUCCESS)
        lost = await repo.mark_lost(first)
        assert lost.latest.finished_at is None
        retry = await asyncio.wait_for(repo.reconcile(lost), 3)
        second = await repo.claim(retry)
        result = await repo.settle(
            second,
            ToolAttemptOutcome(status=Attempt.SUCCEEDED, result=[False, 0, "ok"]),
        )
        assert same_contracts([await repo.get("a")], [result])
        history = await repo.list_attempts("a")
        assert [(a.run_attempt, a.attempt_no, a.status) for a in history] == [
            (1, 1, Attempt.UNKNOWN),
            (2, 2, Attempt.SUCCEEDED),
        ]
        assert not await repo.list_unresolved()

    backend(check, verify)


def test_authority_lost_while_verifying(backend):
    release = None

    async def verify(snapshot):
        await release()
        return ToolResolution(
            attempt_id=snapshot.latest.attempt_id, outcome=Status.SUCCEEDED
        )

    async def check(runs, other, manager):
        nonlocal release
        owner, a = await start(runs)
        b = await other.bind_tools(owner, max_parallel_tools=1)
        unknown = await a.settle(await a.claim(await a.register(intent())), TIMEOUT)

        async def release():
            await runs.release(owner)

        with pytest.raises(RunOwnershipLost):
            await asyncio.wait_for(b.reconcile(unknown), 3)
        new = await runs.bind_tools(
            (await runs.acquire(run_id="r")).ownership, max_parallel_tools=1
        )
        assert await new.get("a") == unknown

    backend(check, verify)


def test_terminal_verification_no_reopen_or_replay(backend):
    mode = "missing"

    async def verify(snapshot):
        assert snapshot.latest.status is Attempt.UNKNOWN
        if mode == "missing":
            return None
        return ToolResolution(
            attempt_id=uuid4() if mode == "wrong" else snapshot.latest.attempt_id,
            outcome=Status.RETRYING if mode == "retry" else Status.SUCCEEDED,
        )

    async def check(runs, other, manager):
        nonlocal mode
        owner, a = await start(runs)
        await a.claim(await a.register(intent()))
        with pytest.raises(PermissionError):
            other.terminal_tools()
        admin = manager.terminal_tools()
        with pytest.raises(InvalidRunTransition):
            await admin.reconcile_terminal_tool("r", "a")
        await runs.request_cancel("r")
        done = await runs.finalize(owner, outcome=WorkflowSucceeded())
        attempts = await runs.list_attempts("r")
        for mode, error in [
            ("missing", ToolOutcomeUnknown),
            ("retry", ToolExecutionConflict),
            ("wrong", ValueError),
        ]:
            with pytest.raises(error):
                await admin.reconcile_terminal_tool("r", "a")
            (unknown,) = await admin.list_unresolved("r")
            assert unknown.record.status is Status.UNKNOWN
        mode = "success"
        saved = await admin.reconcile_terminal_tool("r", "a")
        assert (
            saved.latest == unknown.latest and saved.record.status is Status.SUCCEEDED
        )
        assert not await admin.list_unresolved("r")
        assert await runs.get("r") == done
        assert await runs.list_attempts("r") == attempts

    backend(check, verify)


class ResumeFlow:
    identity = WorkflowIdentity(name="test", version="1")
    input_codec = PydanticInputCodec(WorkflowIdentity, version="1")

    async def run(self, input, *, context):
        pytest.fail("Unexpected restart")


async def inherited(runs, limit):
    await runs.create_with_input(
        run_id="r",
        workflow=ResumeFlow.identity,
        effective_timeout_seconds=60,
        encoded=EncodedWorkflowInput(
            codec_version="1", payload=ResumeFlow.identity.model_dump()
        ),
    )
    owner = (await runs.acquire(run_id="r")).ownership
    return owner, await runs.bind_tools(owner, max_parallel_tools=limit)


@pytest.mark.parametrize("mode", ["missing", "verified", "retry", "disabled"])
def test_resume_before_business_even_without_tool_requests(backend, monkeypatch, mode):
    events = []
    repo = None

    async def verify(item):
        # Re-enter storage during verification. Even the last lost call must
        # already be UNKNOWN before the first external lookup.
        facts = await repo.list_unresolved()
        assert all(f.record.status is not Status.RUNNING for f in facts)
        events.append(item.record.call_id)
        if mode == "missing":
            return None
        return ToolResolution(
            attempt_id=item.latest.attempt_id,
            outcome=Status.RETRYING if mode == "retry" else Status.SUCCEEDED,
        )

    async def check(runs, other, manager):
        nonlocal repo
        owner, tools = await inherited(runs, 3)
        for key in "abc":
            call = await tools.claim(await tools.register(intent(key)))
            if key == "b":
                await tools.settle(call, TIMEOUT)
        waiting = await tools.register(intent("waiting"))
        await runs.release(owner)
        recover = other.recover_tool_attempts

        async def observe(grant):
            nonlocal repo
            repo = await other.bind_tools(grant, max_parallel_tools=3)
            return await recover(grant)

        monkeypatch.setattr(other, "recover_tool_attempts", observe)

        class Flow(ResumeFlow):
            async def resume(self, input, *, context):
                events.append("resume")
                for key in "abc":
                    (history,) = await repo.list_attempts(key)
                    assert history.run_attempt == 1
                    if key == "b":
                        assert history.status is Attempt.TIMED_OUT
                    else:
                        assert history.status is Attempt.UNKNOWN
                        assert history.finished_at is None
                    saved = await repo.get(key)
                    assert saved.record.status is {
                        "verified": Status.SUCCEEDED,
                        "retry": Status.RETRYING,
                    }.get(mode, Status.UNKNOWN)
                assert await repo.get("waiting") == waiting
                if mode in ("missing", "disabled"):
                    assert await repo.claim(waiting) is None
                return "done"

        service = RunService(runtime=Runtime(repository=other))
        result = await asyncio.wait_for(service.resume(run_id="r", workflow=Flow()), 5)
        assert result.output == "done"
        assert events[-1] == "resume"
        assert sorted(events[:-1]) == ([] if mode == "disabled" else list("abc"))
        remaining = await manager.terminal_tools().list_unresolved("r")
        assert len(remaining) == (3 if mode in ("missing", "disabled") else 0)

    backend(check, None if mode == "disabled" else verify)


@pytest.mark.parametrize("mode", ["lost", "wrong", "unavailable"])
def test_resume_rejects_unconfirmed_verification(backend, monkeypatch, mode):
    grant = None
    runs = None

    async def verify(item):
        if mode == "lost":
            await runs.release(grant)
        if mode == "unavailable":
            raise ConnectionError("receipt service offline")
        return ToolResolution(
            attempt_id=uuid4() if mode == "wrong" else item.latest.attempt_id,
            outcome=Status.SUCCEEDED,
        )

    async def check(first, other, manager):
        nonlocal runs
        runs = first
        owner, tools = await inherited(first, 1)
        active = await tools.claim(await tools.register(intent()))
        await first.release(owner)
        recover = other.recover_tool_attempts

        async def observe(ownership):
            nonlocal grant
            grant = ownership
            return await recover(ownership)

        monkeypatch.setattr(other, "recover_tool_attempts", observe)

        class Flow(ResumeFlow):
            async def resume(self, input, *, context):
                pytest.fail("Cannot enter business after failed verification")

        service = RunService(runtime=Runtime(repository=other))
        error = {
            "lost": RunOwnershipLost,
            "wrong": ValueError,
            "unavailable": ConnectionError,
        }
        with pytest.raises(error[mode]):
            await asyncio.wait_for(service.resume(run_id="r", workflow=Flow()), 5)
        owner = (await first.acquire(run_id="r")).ownership
        assert owner.attempt == 3
        current = await first.bind_tools(owner, max_parallel_tools=1)
        assert await current.get("a") == active.mark_lost(successor_run_attempt=2)

    backend(check, verify)


def test_resume_reuses_settled_tool_before_checkpoint_advance(backend):
    calls = []

    async def read(call, context):
        calls.append(context.attempt)
        return {"value": False}

    async def check(runs, other, manager):
        config = AgentConfig(
            name="tools",
            instructions="test",
            model_settings=ModelSettings(model="x", max_output_tokens=20),
            limits=AgentLimits(max_steps=3, max_parallel_tools=2),
            allowed_tools=("demo__read",),
            model_timeout_seconds=10,
            default_tool_timeout_seconds=2,
        )
        registry = ToolRegistry()
        registry.register(
            ToolBinding(
                source="demo",
                name="read",
                description="read",
                input_schema={"type": "object"},
                handler=read,
                effect=ToolEffect.READ_ONLY,
            )
        )

        class Flow(ResumeFlow):
            def __init__(self, runtime):
                self.factory = AgentExecutionFactory(runtime=runtime)

            async def run(self, input, *, context):
                await self.invoke(context)
                raise asyncio.CancelledError()

            async def resume(self, input, *, context):
                return await self.invoke(context)

            async def invoke(self, context):
                handle = await self.factory.create(context=context, config=config)
                executor = ToolExecutor(
                    registry.view(handle.context, allowed_names=config.allowed_tools),
                    default_timeout_seconds=2,
                )
                request = ToolExecutionRequest(
                    decision_id="d", step=1, index=0, name="demo__read", arguments={}
                )
                result = await handle.execute_tool(executor, request)
                history = await handle._tool_repository.list_attempts(
                    request.call_id("r")
                )
                assert len(history) == 1 and history[0].run_attempt == 1
                return result.output

        first = Runtime(repository=runs)
        with pytest.raises(asyncio.CancelledError):
            await RunService(runtime=first).run(
                workflow=Flow(first),
                input=Flow.identity,
                options=RunOptions(run_id="r"),
            )
        second = Runtime(repository=other)
        result = await RunService(runtime=second).resume(
            run_id="r", workflow=Flow(second)
        )
        assert result.output == {"value": False}
        assert calls == [1]

    backend(check)
