import asyncio
import os
from pathlib import Path
from psycopg import AsyncConnection

import pytest
from pydantic import SecretStr

from ai_read_harness.agent.result import AgentStopped, AgentUsage
from ai_read_harness.agent.stopping import AgentStopReason
from ai_read_harness.assembly import postgres_runtime
from ai_read_harness.checkpoints import RecoveryIncompatible
from ai_read_harness.run.exceptions import RunAlreadyExists, RunNotFound
from ai_read_harness.run.models import RunOptions
from ai_read_harness.run.service import RunService
from ai_read_harness.scheduler import WorkflowRegistry
from ai_read_harness.storage.postgres import PostgresStore
from app.infrastructure.postgres.database import migrate_app, open_app_pool
from app.infrastructure.postgres.tasks import PostgresTaskRepository
from app.tasks.dispatcher import TaskDispatcher
from app.tasks.delivery import DeliveryRejected
from app.tasks.service import TaskService, TaskNotFound
from app.tasks.status import task_status
from .test_admission import Data, Definition, Echo


class Execute(Echo):
    def __init__(self):
        self.calls = []

    async def run(self, input, *, context):
        self.calls.append(input.text)
        if input.text == "fail":
            raise RuntimeError("hidden")
        return input


class Ordered(Definition):
    def __init__(self):
        self.workflow = Execute()
        self.prepared = []

    def ordering_key(self, request):
        return request.input["session"]

    async def prepare_input(self, task):
        self.prepared.append(task.task_id)
        return await super().prepare_input(task)

    async def validate_output(self, task, output):
        if output.text == "stop":
            return AgentStopped(
                reason=AgentStopReason.STEP_LIMIT,
                usage=AgentUsage(steps=1, reported_tokens=3, unknown_usage_steps=0),
            )
        if output.text == "blocked":
            raise DeliveryRejected()
        return output.model_dump()


def registry_for(workflow):
    registry = WorkflowRegistry()
    registry.register(identity=workflow.identity, factory=lambda: workflow)
    return registry


async def test_verify_and_fence_memory():
    workflow = Execute()
    runs = RunService.in_memory(registry=registry_for(workflow))
    intent = runs.prepare_submission(workflow=workflow, input=Data(text="test"))
    record = await runs.cancel_submission(intent)
    assert record.status == "cancelled"
    assert await runs.cancel_submission(intent) == record
    with pytest.raises(RunAlreadyExists):
        await runs.submit_prepared(intent)
    for change in ({"effective_timeout_seconds": 1.0}, {"output_codec_version": "v2"}):
        with pytest.raises(RecoveryIncompatible):
            await runs.verify_submission(intent.model_copy(update=change))
    assert not workflow.calls


def test_postgres_handoff():
    dsn = os.environ.get("TEST_HANDOFF_POSTGRES_URL")
    if not dsn:
        pytest.skip("Requires a separate disposable handoff database")
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(exercise(dsn))


async def exercise(dsn):
    url = SecretStr(dsn)
    definition = Ordered()
    registry = registry_for(definition.workflow)
    # Create exactly the prior schema before testing the upgrade.
    async with await AsyncConnection.connect(dsn) as conn:
        path = (
            Path(__file__).resolve().parents[3]
            / "app/infrastructure/postgres/migrations/0001_tasks.sql"
        )
        await conn.execute(path.read_text(encoding="utf8"))
    await migrate_app(url)
    async with PostgresStore.connect(dsn) as store, open_app_pool(url) as pool:
        await store.migrate()
        runs = RunService(
            runtime=await postgres_runtime(store=store), registry=registry
        )
        async with pool.connection() as conn:
            await conn.execute(
                "CREATE TABLE ai_read_app.history(task_id text PRIMARY KEY)"
            )
        fail_once = True

        async def publish(conn, task):
            nonlocal fail_once
            await conn.execute(
                "INSERT INTO ai_read_app.history VALUES (%s)", (task.task_id,)
            )
            if fail_once:
                fail_once = False
                raise RuntimeError("simulated crash")

        repo = PostgresTaskRepository(pool, writers={"echo": publish})
        tasks = TaskService(
            repository=repo, registry=registry, definitions={"echo": definition}
        )

        def dispatcher():
            return TaskDispatcher(tasks=tasks, runs=runs)

        async def add(text, session=None):
            return await tasks.accept(
                user_id="a",
                task_type="echo",
                idempotency_key=text,
                input={"text": text, "session": session or text},
            )

        async def get(task):
            return await repo.get(user_id="a", task_id=task.task_id)

        async def cancel(task):
            return await tasks.cancel(user_id="a", task_id=task.task_id)

        async def tick():
            await dispatcher().poll()

        one = await add("one", "book")
        two = await add("two", "book")
        local = await add("local")
        with pytest.raises(TaskNotFound):
            await tasks.cancel(user_id="b", task_id=local.task_id)
        assert task_status(await cancel(local)) == "cancelled"
        with pytest.raises(RunNotFound):
            await runs.get(local.run_id)
        fence = await add("fence")
        conflict = await add("conflict")
        await tick()
        assert (await get(two)).submission() is None
        frozen = (await get(one)).submission()
        await runs.submit_prepared(frozen)  # simulate missing acknowledgement
        delayed = (await get(fence)).submission()
        await cancel(fence)
        await runs.submit(
            workflow=definition.workflow,
            input=Data(text="foreign"),
            options=RunOptions(run_id=conflict.run_id),
        )
        await cancel(conflict)
        await tick()
        assert (await get(conflict)).submission_status == "blocked"
        assert (await runs.get(conflict.run_id)).status == "queued"
        assert (await runs.get(fence.run_id)).status == "cancelled"
        with pytest.raises(RunAlreadyExists):
            await runs.submit_prepared(delayed)
        assert (await get(one)).submission_status == "submitted"
        assert definition.prepared.count(one.task_id) == 1
        await runs.dispatch_scheduled(one.run_id)
        await cancel(one)  # success already committed
        await tick()
        assert not fail_once
        assert task_status(await get(one), await runs.get(one.run_id)) == "finalizing"
        assert (await get(two)).submission() is None
        await asyncio.gather(tick(), tick(), tick())
        assert (await get(one)).result == {"text": "one"}
        assert definition.workflow.calls == ["one"]
        async with pool.connection() as conn:
            assert await (
                await conn.execute("SELECT count(*) FROM ai_read_app.history")
            ).fetchone() == (1,)
        await tick()
        assert (await get(two)).submission() is not None
        await tick()
        await cancel(two)
        await tick()
        assert task_status(await get(two), await runs.get(two.run_id)) == "cancelled"

        for text, status in [
            ("stop", "stopped"),
            ("fail", "failed"),
            ("blocked", "failed"),
        ]:
            item = await add(text)
            await tick()
            await tick()
            await runs.dispatch_scheduled(item.run_id)
            await tick()
            saved = await get(item)
            assert task_status(saved, await runs.get(item.run_id)) == status
            assert saved.result is None
            if text == "stop":
                assert saved.stopped.usage.reported_tokens == 3
            if text == "blocked":
                assert saved.delivery_status == "blocked"
        later = await add("later", "blocked")
        await tick()
        assert (await get(later)).submission() is None

        corrupt = await add("corrupt")
        revoked = await add("revoked")
        await tick()
        async with pool.connection() as conn:
            await conn.execute(
                "UPDATE ai_read_app.tasks SET submission_json='{}' WHERE task_id=%s",
                (corrupt.task_id,),
            )
        definition.denied = True
        await tick()
        assert (await get(corrupt)).error_code == "TASK_HANDOFF_CORRUPT"
        assert (await get(revoked)).error_code == "TASK_ACCESS_OR_INPUT_REJECTED"
        for denied in (revoked, corrupt):
            with pytest.raises(RunNotFound):
                await runs.get(denied.run_id)
        definition.denied = False
        finished = await add("lost_access")
        await tick()
        await tick()
        await runs.dispatch_scheduled(finished.run_id)
        definition.denied = True
        await tick()
        assert (await get(finished)).delivery_status == "blocked"
        definition.denied = False

        racing = await add("racing")
        await tick()
        intent = (await get(racing)).submission()
        submitted, cancelled = await asyncio.gather(
            runs.submit_prepared(intent),
            runs.cancel_submission(intent),
            return_exceptions=True,
        )
        assert cancelled.status == "cancelled"
        assert isinstance(submitted, RunAlreadyExists) or submitted.status == "queued"
        await cancel(racing)
        await tick()
        await tick()
        assert (await get(racing)).delivery_status == "skipped"
        async with pool.connection() as conn:
            assert await (
                await conn.execute("SELECT count(*) FROM ai_read_app.history")
            ).fetchone() == (1,)
