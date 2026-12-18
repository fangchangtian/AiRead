import asyncio
from uuid import uuid4

import pytest
from ai_read_harness.checkpoints import (
    CheckpointConflict,
    CheckpointPayload,
    CheckpointScope,
    RecoveryIncompatible,
    RecoveryResourceMissing,
    WorkflowIdentity,
)
from ai_read_harness.context.recovery import (
    MaterialKey,
    MaterialRecoveryMode,
    MaterialSnapshot,
    digest,
)
from ai_read_harness.contracts import Contract
from ai_read_harness.exceptions import RunControlError
from ai_read_harness.run.exceptions import RunOwnershipLost, RunResultUnavailable
from ai_read_harness.run.models import RunOptions
from ai_read_harness.run.result import RunCancelled, RunFailed
from ai_read_harness.run.service import RunService
from ai_read_harness.runtime import Runtime
from ai_read_harness.runtime.recovery import RecoveryFactory
from ai_read_harness.workflows import PydanticInputCodec
from ai_read_harness.workflows.inputs import EncodedWorkflowInput


class Item(Contract):
    value: str


class Flow:
    identity = WorkflowIdentity(name="flow", version="1")
    input_codec = PydanticInputCodec(Item, version="1")


def material():
    data = {"text": "original"}
    return MaterialSnapshot.create(
        key=MaterialKey(
            run_id="r",
            model_step=1,
            provider_name="source",
            provider_input_fingerprint="x",
        ),
        mode=MaterialRecoveryMode.SNAPSHOT,
        provider_version="1",
        payload=data,
        content_digest=digest(data),
    )


def test_runtime_scopes_and_successor(backend, agent):
    async def check(repo, other):
        first = Runtime(repository=repo)
        second = Runtime(repository=other)
        old = RecoveryFactory(runtime=first)
        new = RecoveryFactory(runtime=second)
        history = []
        marker = material()
        request = uuid4()
        resume = asyncio.Event()
        children = []

        class Example(Flow):
            async def run(self, input, *, context):
                assert context.run_context.attempt == 1
                return await self._execute(input, context=context)

            async def resume(self, input, *, context):
                assert context.run_context.attempt > 1
                return await self._execute(input, context=context)

            async def _execute(self, input, *, context):
                initial = context.run_context.attempt == 1
                factory, wrong = (old, new) if initial else (new, old)
                with pytest.raises(RunControlError):
                    await wrong.workflow_checkpoints(context=context)
                wf = await factory.workflow_checkpoints(context=context)
                bound = await factory.prepare_agent(context=context, **agent())
                assert bound.materials.context is context.run_context
                assert input.value == "saved"
                if initial:
                    assert await wf.load() is None
                    assert await bound.checkpoints.load() is None
                    for handle, label in (
                        (wf, "workflow"),
                        (bound.checkpoints, "agent"),
                    ):
                        ref = await handle.commit(
                            commit_id=request,
                            expected_revision=None,
                            payload=CheckpointPayload(
                                format="json", version="1", data=label.encode()
                            ),
                        )
                        assert ref.key.scope.value == label
                    await bound.materials.commit(marker)
                    history.append((wf, bound))

                    async def inherited():
                        await resume.wait()
                        await wf.load()

                    children.append(asyncio.create_task(inherited()))
                    raise asyncio.CancelledError()
                previous, former = history[0]
                with pytest.raises(RunControlError):
                    await previous.load()
                with pytest.raises(RunControlError):
                    await former.materials.commit(marker)
                assert bound.snapshot == former.snapshot
                assert (await wf.load()).payload.data == b"workflow"
                assert (await bound.checkpoints.load()).payload.data == b"agent"
                assert (
                    await wf.get_commit(commit_id=request)
                ).ref.key.scope == CheckpointScope.WORKFLOW
                assert (
                    await bound.checkpoints.get_commit(commit_id=request)
                ).attempt == 1
                assert await bound.materials.load(marker.key) == marker
                return input.value

        with pytest.raises(asyncio.CancelledError):
            await RunService(runtime=first).run(
                workflow=Example(),
                input=Item(value="saved"),
                options=RunOptions(run_id="r"),
            )
        resume.set()
        with pytest.raises(RunControlError):
            await children[0]
        attempt = await other.acquire(run_id="r")
        result = await second.execute(
            attempt=attempt, workflow=Example(), input=Item(value="wrong")
        )
        assert result.output == "saved"

    backend(check)


@pytest.mark.parametrize("stop", ["cancel", "timeout", "transfer"])
def test_recovery_operations_fenced_together(backend, agent, stop):
    from ai_read_harness.exceptions import ExecutionTimeoutError
    from ai_read_harness.run.context import RunContext
    from ai_read_harness.run.exceptions import (
        RunCancellationRequested,
        RunOwnershipLost,
    )

    async def check(repo, other):
        await repo.create_with_input(
            run_id="r",
            workflow=Flow.identity,
            effective_timeout_seconds=0.5 if stop == "timeout" else 60,
            encoded=EncodedWorkflowInput(codec_version="1", payload={"value": "saved"}),
        )
        owner = (await repo.acquire(run_id="r")).ownership
        snapshots = repo.bind_agent_recovery(owner)
        args = agent()
        await snapshots.commit(**args)
        cp = repo.bind_checkpoints(owner)
        materials = repo.bind_material_recovery(
            owner, context=RunContext(run_id="r", attempt=1, deadline=None), agent=True
        )
        marker = material()
        await materials.commit(marker)
        commit = dict(
            expected_revision=None,
            commit_id=uuid4(),
            payload=CheckpointPayload(format="text", version="1", data=b"saved"),
        )
        scopes = (CheckpointScope.WORKFLOW, CheckpointScope.AGENT)
        for scope in scopes:
            await cp.commit(scope, **commit)
        if stop == "cancel":
            await other.request_cancel("r")
            error = RunCancellationRequested
        elif stop == "timeout":
            await asyncio.sleep(0.55)
            error = ExecutionTimeoutError
        else:
            await repo.release(owner)
            successor = (await other.acquire(run_id="r")).ownership
            error = RunOwnershipLost

        with pytest.raises(error):
            await repo.load_workflow_input(owner)
        with pytest.raises(error):
            await snapshots.load()
        with pytest.raises(error):
            await snapshots.commit(**args)
        with pytest.raises(error):
            await materials.load(marker.key)
        with pytest.raises(error):
            await materials.commit(marker)
        for scope in scopes:
            with pytest.raises(error):
                await cp.load(scope)
            with pytest.raises(error):
                await cp.get_commit(scope, commit_id=commit["commit_id"])
            with pytest.raises(error):
                await cp.commit(scope, **commit)
            with pytest.raises(error):
                await cp.commit(
                    scope,
                    commit_id=uuid4(),
                    expected_revision=1,
                    payload=commit["payload"],
                )
            if stop == "transfer":
                current = other.bind_checkpoints(successor)
                assert (await current.load(scope)).ref.revision == 1
        if stop == "transfer":
            await other.release(successor)
        else:
            await repo.release(owner)

    backend(check)


def test_resume_between_tool_settlement_and_checkpoint(backend, agent):
    from ai_read_harness.agent.execution import ToolExecutionRequest
    from ai_read_harness.runtime.execution import AgentExecutionFactory
    from ai_read_harness.tools import (
        ToolBinding,
        ToolEffect,
        ToolExecutionConflict,
        ToolExecutor,
        ToolRegistry,
    )

    async def check(repo, other):
        calls = []
        token = uuid4()
        marker = material()

        async def read(call, context):
            calls.append(context.attempt)
            return {"attempt": context.attempt}

        class Example(Flow):
            def __init__(self, runtime):
                self.factory = RecoveryFactory(runtime=runtime)
                self.execution = AgentExecutionFactory(runtime=runtime)

            async def run(self, input, *, context):
                assert context.run_context.attempt == 1
                return await self._execute(input, context=context)

            async def resume(self, input, *, context):
                assert context.run_context.attempt > 1
                return await self._execute(input, context=context)

            async def _execute(self, input, *, context):
                run = context.run_context
                assert input.value == "saved"
                wf = await self.factory.workflow_checkpoints(context=context)
                registry = ToolRegistry()
                registry.register(
                    ToolBinding(
                        source="book",
                        name="read",
                        description="read",
                        input_schema={"type": "object"},
                        handler=read,
                        effect=ToolEffect.READ_ONLY,
                    )
                )
                if run.attempt == 2:
                    with pytest.raises(RecoveryIncompatible):
                        await self.factory.prepare_agent(
                            context=context, **agent(input.value, context=run)
                        )
                args = agent(
                    input.value,
                    registry=registry,
                    context=run,
                    allowed_tools=("book__read",),
                )
                bound = await self.factory.prepare_agent(context=context, **args)
                config = args["config"]
                handle = await self.execution.create(context=context, config=config)
                executor = ToolExecutor(
                    registry.view(run, allowed_names=config.allowed_tools),
                    default_timeout_seconds=config.default_tool_timeout_seconds,
                )
                cp = bound.checkpoints
                decision = ToolExecutionRequest(
                    decision_id="d", step=1, index=0, name="book__read", arguments={}
                )
                pending = dict(
                    commit_id=token,
                    expected_revision=None,
                    payload=CheckpointPayload(
                        format="json",
                        version="1",
                        data=decision.model_dump_json().encode(),
                    ),
                )
                if run.attempt == 1:
                    await wf.commit(
                        commit_id=token,
                        expected_revision=None,
                        payload=CheckpointPayload(
                            format="text", version="1", data=b"agent"
                        ),
                    )
                    await bound.materials.commit(marker)
                    await cp.commit(**pending)
                    assert (await handle.execute_tool(executor, decision)).output == {
                        "attempt": 1
                    }
                    raise asyncio.CancelledError()

                assert (await wf.load()).payload.data == b"agent"
                assert await bound.materials.load(marker.key) == marker
                head = await cp.load()
                restored = ToolExecutionRequest.model_validate_json(head.payload.data)
                assert restored == decision
                with pytest.raises(ToolExecutionConflict):
                    await handle.execute_tool(
                        executor, restored.model_copy(update={"arguments": {"page": 2}})
                    )
                result = await handle.execute_tool(executor, restored)
                assert result.output == {"attempt": 1}
                advanced = await cp.commit(
                    commit_id=uuid4(),
                    expected_revision=head.ref.revision,
                    payload=CheckpointPayload(format="text", version="1", data=b"done"),
                )
                assert advanced.revision == 2
                assert await cp.commit(**pending) == head.ref
                assert (await cp.get_commit(commit_id=token)).attempt == 1
                assert (await cp.load()).ref == advanced
                assert (await wf.load()).ref.revision == 1
                return result.output

        first = Runtime(repository=repo)
        with pytest.raises(asyncio.CancelledError):
            await RunService(runtime=first).run(
                workflow=Example(first),
                input=Item(value="saved"),
                options=RunOptions(run_id="r"),
            )
        second = Runtime(repository=other)
        outcome = await second.execute(
            attempt=await other.acquire(run_id="r"),
            workflow=Example(second),
            input=Item(value="replacement"),
        )
        assert outcome.output == {"attempt": 1}
        assert calls == [1]

    backend(check)


@pytest.mark.parametrize("failure", ["codec", "removed", "missing"])
def test_refuse_input_fallback(backend, failure):
    from ai_read_harness.workflows.inputs import EncodedWorkflowInput

    async def check(repo, other):
        invoked = []

        class Example:
            identity = Flow.identity

            async def run(self, input, *, context):
                invoked.append(input)

        if failure != "removed":
            Example.input_codec = Flow.input_codec
        args = dict(run_id="r", workflow=Flow.identity, effective_timeout_seconds=60)
        if failure == "missing":
            await repo.create(**args)
        else:
            await repo.create_with_input(
                **args,
                encoded=EncodedWorkflowInput(
                    codec_version="2", payload={"value": "saved"}
                ),
            )
        error = (
            RecoveryResourceMissing if failure == "missing" else RecoveryIncompatible
        )
        with pytest.raises(error):
            await Runtime(repository=repo).execute(
                attempt=await repo.acquire(run_id="r"),
                workflow=Example(),
                input="fallback",
            )
        assert not invoked
        assert (await other.list_attempts("r"))[-1].error_code == error.code

    backend(check)


def test_agent_rejects_changed_identity_and_checkpoint_conflict(backend, agent):
    async def check(repo, other):
        runtime = Runtime(repository=repo)
        factory = RecoveryFactory(runtime=runtime)

        class Example(Flow):
            async def run(self, input, *, context):
                bound = await factory.prepare_agent(context=context, **agent())
                with pytest.raises(RecoveryIncompatible):
                    await factory.prepare_agent(context=context, **agent("changed"))
                assert (
                    bound.snapshot
                    == (
                        await factory.prepare_agent(context=context, **agent())
                    ).snapshot
                )
                kwargs = dict(
                    expected_revision=None,
                    payload=CheckpointPayload(format="test", version="1", data=b"x"),
                )
                await bound.checkpoints.commit(commit_id=uuid4(), **kwargs)
                with pytest.raises(CheckpointConflict):
                    await bound.checkpoints.commit(commit_id=uuid4(), **kwargs)
                await factory.prepare_agent(context=context, **agent("changed"))

        result = await RunService(runtime=runtime).run(
            workflow=Example(),
            input=Item(value="saved"),
            options=RunOptions(run_id="r"),
        )
        assert isinstance(result, RunFailed)
        assert result.failure.code == "WORKFLOW_EXECUTION_FAILED"

    backend(check)


def test_plain_workflow_and_independent_materials(backend):
    async def check(repo, other):
        runtime = Runtime(repository=repo)
        factory = RecoveryFactory(runtime=runtime)
        original = object()

        class Ordinary:
            identity = Flow.identity

            async def run(self, input, *, context):
                assert input is original
                with pytest.raises(RecoveryResourceMissing):
                    await factory.workflow_checkpoints(context=context)
                scoped = await factory.standalone_materials(context=context)
                return await scoped.commit(material())

        result = await RunService(runtime=runtime).run(
            workflow=Ordinary(), input=original, options=RunOptions(run_id="r")
        )
        assert result.output == material()

    backend(check)


def test_no_implicit_agent_initialization_on_takeover(backend, agent):
    async def check(repo, other):
        await repo.create(
            run_id="r", workflow=Flow.identity, effective_timeout_seconds=60
        )
        await repo.release((await repo.acquire(run_id="r")).ownership)
        runtime = Runtime(repository=other)
        factory = RecoveryFactory(runtime=runtime)

        class Ordinary:
            identity = Flow.identity

            async def resume(self, input, *, context):
                with pytest.raises(RecoveryResourceMissing):
                    await factory.prepare_agent(context=context, **agent())
                raise asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            await runtime.execute(
                attempt=await other.acquire(run_id="r"), workflow=Ordinary(), input=None
            )
        successor = await repo.acquire(run_id="r")
        assert await repo.bind_agent_recovery(successor.ownership).load() is None
        await repo.release(successor.ownership)

    backend(check)


def test_service_resume_uses_original_input_and_deadline(backend):
    async def check(repo, other):
        entries = []

        class Example(Flow):
            async def run(self, input, *, context):
                entries.append(("first", input.value, context.run_context.attempt))
                raise asyncio.CancelledError()

            async def resume(self, input, *, context):
                entries.append(("resume", input.value, context.run_context.attempt))
                return input.value

        await repo.create_with_input(
            run_id="r",
            workflow=Flow.identity,
            effective_timeout_seconds=60,
            encoded=EncodedWorkflowInput(codec_version="1", payload={"value": "saved"}),
        )
        service = RunService(runtime=Runtime(repository=other))
        with pytest.raises(RecoveryIncompatible):
            await service.resume(run_id="r", workflow=Flow())
        changed = Example()
        changed.identity = WorkflowIdentity(name="flow", version="2")
        with pytest.raises(RecoveryIncompatible):
            await service.resume(run_id="r", workflow=changed)
        assert not await repo.list_attempts("r")
        with pytest.raises(asyncio.CancelledError):
            await service.resume(run_id="r", workflow=Example())
        deadline = (await repo.get("r")).deadline_at
        assert deadline is not None
        successor = RunService(runtime=Runtime(repository=repo))
        result = await successor.resume(run_id="r", workflow=Example())
        assert result.output == "saved"
        assert (await other.get("r")).deadline_at == deadline
        with pytest.raises(RunResultUnavailable):
            await service.resume(run_id="r", workflow=Example())
        assert entries == [("first", "saved", 1), ("resume", "saved", 2)]
        assert len(await repo.list_attempts("r")) == 2

    backend(check)


@pytest.mark.parametrize(
    "case", ["busy", "cancelled", "expired", "missing", "codec", "direct"]
)
def test_service_resume_refuses_unsafe_dispatch(backend, case):
    async def check(repo, other):
        entries = []

        class Example(Flow):
            async def run(self, input, *, context):
                entries.append("run")

            async def resume(self, input, *, context):
                entries.append("resume")

        args = dict(
            run_id="r",
            workflow=Flow.identity,
            effective_timeout_seconds=0.02 if case == "expired" else 60,
        )
        if case == "missing":
            await repo.create(**args)
        else:
            await repo.create_with_input(
                **args,
                encoded=EncodedWorkflowInput(
                    codec_version="2" if case == "codec" else "1",
                    payload={"value": "saved"},
                ),
            )
        first = await repo.acquire(run_id="r")
        if case != "busy":
            await repo.release(first.ownership)
        service = RunService(runtime=Runtime(repository=other))
        if case == "expired":
            await asyncio.sleep(0.04)
        if case == "cancelled":
            await service.cancel("r")
            assert isinstance(
                await service.resume(run_id="r", workflow=Example()), RunCancelled
            )
        elif case == "direct":
            workflow = Example()
            workflow.resume = None
            with pytest.raises(RecoveryIncompatible):
                await Runtime(repository=other).execute(
                    attempt=await other.acquire(run_id="r"),
                    workflow=workflow,
                    input=None,
                )
        else:
            error = {
                "missing": RecoveryResourceMissing,
                "codec": RecoveryIncompatible,
            }.get(case, RunOwnershipLost)
            with pytest.raises(error):
                await service.resume(run_id="r", workflow=Example())
        assert not entries
        assert len(await repo.list_attempts("r")) == (
            2 if case in ("missing", "codec", "direct") else 1
        )
        if case == "busy":
            await repo.release(first.ownership)

    backend(check)


def test_pre_entry_evidence_survives_takeover(backend, agent):
    async def check(repo, other):
        class Example(Flow):
            def __init__(self, runtime):
                self.factory = RecoveryFactory(runtime=runtime)

            async def run(self, input, *, context):
                handle = await self.factory.workflow_checkpoints(context=context)
                position = await handle.commit(
                    expected_revision=None,
                    commit_id=uuid4(),
                    payload=CheckpointPayload(
                        format="test", version="1", data=b"before"
                    ),
                )
                for _ in range(2):
                    await self.factory.record_before_agent(
                        context=context, position=position, identity=agent()["identity"]
                    )
                raise asyncio.CancelledError()

            async def resume(self, input, *, context):
                handle = await self.factory.workflow_checkpoints(context=context)
                assert (await handle.load()).payload.data == b"before"
                with pytest.raises(RecoveryIncompatible):
                    await self.factory.prepare_agent(
                        context=context, **agent("changed")
                    )
                a, b = await asyncio.gather(
                    *(
                        self.factory.prepare_agent(context=context, **agent())
                        for _ in range(2)
                    )
                )
                assert a.snapshot == b.snapshot
                return a.snapshot.run_id

        first = Runtime(repository=repo)
        second = Runtime(repository=other)
        with pytest.raises(asyncio.CancelledError):
            await RunService(runtime=first).run(
                workflow=Example(first),
                input=Item(value="saved"),
                options=RunOptions(run_id="r"),
            )
        result = await RunService(runtime=second).resume(
            run_id="r", workflow=Example(second)
        )
        assert result.output == "r"

    backend(check)


async def entry_setup(repo, agent):
    await repo.create_with_input(
        run_id="r",
        workflow=Flow.identity,
        effective_timeout_seconds=60,
        encoded=EncodedWorkflowInput(codec_version="1", payload={"value": "saved"}),
    )
    owner = (await repo.acquire(run_id="r")).ownership
    position = await repo.bind_checkpoints(owner).commit(
        CheckpointScope.WORKFLOW,
        expected_revision=None,
        commit_id=uuid4(),
        payload=CheckpointPayload(format="test", version="1", data=b"before"),
    )
    await repo.bind_agent_recovery(owner).record_before_entry(
        position=position, identity=agent()["identity"]
    )
    return owner, position


@pytest.mark.parametrize(
    "case", ["advanced", "tool", "material", "agent", "consumed", "damaged", "cancel"]
)
def test_reject_invalid_entry_evidence(backend, agent, case):
    from ai_read_harness.checkpoints import InvalidCheckpoint
    from ai_read_harness.run.context import RunContext
    from ai_read_harness.storage.memory import MemoryStore
    from ai_read_harness.tools import RetryPolicy, ToolExecutionIntent

    async def check(repo, other):
        owner, position = await entry_setup(repo, agent)
        expected = CheckpointConflict
        if case == "advanced":
            await repo.bind_checkpoints(owner).commit(
                CheckpointScope.WORKFLOW,
                expected_revision=1,
                commit_id=uuid4(),
                payload=CheckpointPayload(format="test", version="1", data=b"after"),
            )
        elif case == "tool":
            tools = await repo.bind_tools(owner, max_parallel_tools=1)
            await tools.register(
                ToolExecutionIntent(
                    run_id="r",
                    call_id="a",
                    tool_name="demo__read",
                    arguments={},
                    idempotency_key="a",
                    retry_policy=RetryPolicy.VERIFY_FIRST,
                )
            )
        elif case == "material":
            materials = repo.bind_material_recovery(
                owner,
                context=RunContext(run_id="r", attempt=1, deadline=None),
                agent=False,
            )
            await materials.commit(material())
        elif case == "agent":
            # Simulate an inconsistent restore: old evidence alongside newer Agent history.
            store = repo._store
            if isinstance(store, MemoryStore):
                evidence = store._agent_entries["r"]
            else:
                from psycopg import sql

                entries = sql.Identifier(store.schema, "agent_entries")
                async with store.transaction() as cur:
                    await cur.execute(
                        sql.SQL(
                            "SELECT evidence::text FROM {} WHERE run_id='r'"
                        ).format(entries)
                    )
                    evidence = (await cur.fetchone())[0]
            await repo.bind_agent_recovery(owner).commit(**agent())
            await repo.bind_checkpoints(owner).commit(
                CheckpointScope.AGENT,
                expected_revision=None,
                commit_id=uuid4(),
                payload=CheckpointPayload(format="test", version="1", data=b"decision"),
            )
            if isinstance(store, MemoryStore):
                del store._agent_snapshots["r"]
                store._agent_entries["r"] = evidence
            else:
                async with store.transaction() as cur:
                    await cur.execute(
                        sql.SQL("DELETE FROM {} WHERE run_id='r'").format(
                            sql.Identifier(store.schema, "agent_recovery_snapshots")
                        )
                    )
                    await cur.execute(
                        sql.SQL(
                            "UPDATE {} SET evidence=%s::json WHERE run_id='r'"
                        ).format(entries),
                        (evidence,),
                    )
        elif case in ("consumed", "damaged"):
            store = repo._store
            if case == "consumed":
                await repo.bind_agent_recovery(owner).commit(**agent())
                expected = RecoveryResourceMissing
            else:
                expected = InvalidCheckpoint
            if isinstance(store, MemoryStore):
                if case == "consumed":
                    del store._agent_snapshots["r"]
                else:
                    store._agent_entries["r"] = "{}"
            else:
                from psycopg import sql

                async with store.transaction() as cur:
                    if case == "consumed":
                        await cur.execute(
                            sql.SQL("DELETE FROM {} WHERE run_id='r'").format(
                                sql.Identifier(store.schema, "agent_recovery_snapshots")
                            )
                        )
                    else:
                        await cur.execute(
                            sql.SQL(
                                "UPDATE {} SET evidence=json_build_object('run_id',run_id)"
                            ).format(sql.Identifier(store.schema, "agent_entries"))
                        )
        await repo.release(owner)
        successor = (await other.acquire(run_id="r")).ownership
        current = other.bind_agent_recovery(successor)
        with pytest.raises(RunControlError):
            await repo.bind_agent_recovery(owner).commit(**agent())
        with pytest.raises(CheckpointConflict):
            await current.record_before_entry(
                position=position, identity=agent()["identity"]
            )
        if case == "cancel":
            await other.request_cancel("r")
            expected = RunControlError
        with pytest.raises(expected):
            await current.commit(**agent())
        if case != "cancel":
            assert await current.load() is None

    backend(check)


def test_entry_consumption_rolls_back_with_snapshot(database, agent):
    from ai_read_harness.storage.postgres import PostgresRunRepository
    from ai_read_harness.run.exceptions import RunRepositoryUnavailable
    from psycopg import sql

    async def check(store, dsn):
        await store.migrate()
        repo = PostgresRunRepository(store)
        owner, _ = await entry_setup(repo, agent)
        await repo.release(owner)
        handle = repo.bind_agent_recovery((await repo.acquire(run_id="r")).ownership)
        table = sql.Identifier(store.schema, "agent_recovery_snapshots")
        async with store.transaction() as cur:
            await cur.execute(
                sql.SQL("ALTER TABLE {} ADD CONSTRAINT deny CHECK(false)").format(table)
            )
        with pytest.raises(RunRepositoryUnavailable):
            await handle.commit(**agent())
        assert await handle.load() is None
        async with store.transaction() as cur:
            await cur.execute(
                sql.SQL("ALTER TABLE {} DROP CONSTRAINT deny").format(table)
            )
        assert (await handle.commit(**agent())).run_id == "r"

    database(check)
