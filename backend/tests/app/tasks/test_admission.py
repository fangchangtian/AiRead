import asyncio
import os
from uuid import uuid4

import pytest
from psycopg.errors import UniqueViolation
from psycopg_pool import PoolClosed
from pydantic import SecretStr, ValidationError

from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.contracts import Contract
from ai_read_harness.scheduler import WorkflowRegistry
from ai_read_harness.workflows import PydanticInputCodec, PydanticOutputCodec
from app.infrastructure.postgres import tasks
from app.infrastructure.postgres.database import (
    AppSchemaMismatch,
    migrate_app,
    open_app_pool,
)
from app.shared.exceptions import Unauthorized
from app.tasks.models import SubmissionStatus
from app.tasks.repository import TaskConflict
from app.tasks.service import TaskService, UnknownTaskType, TaskNotFound


class Data(Contract):
    text: str


class Echo:
    identity = WorkflowIdentity(name="echo", version="1")
    input_codec = PydanticInputCodec(Data, version="1")
    output_codec = PydanticOutputCodec(Data, version="1")

    async def run(self, input, *, context):
        raise AssertionError("Acceptance must not execute a Workflow")

    async def resume(self, input, *, context):
        raise AssertionError("Acceptance must not resume a Workflow")


class Definition:
    workflow = Echo()
    denied = False

    async def authorize(self, request):
        if self.denied:
            raise Unauthorized()
        request.input.clear()

    async def prepare_input(self, task):
        return Data(text=task.input["text"])

    async def validate_output(self, task, output):
        return output.model_dump()


def service(pool, definition):
    registry = WorkflowRegistry()
    registry.register(
        identity=definition.workflow.identity, factory=lambda: definition.workflow
    )
    return TaskService(
        repository=tasks.PostgresTaskRepository(pool),
        definitions={"echo": definition, "other": definition},
        registry=registry,
    )


async def test_rejection_before_database():
    definition = Definition()
    api = service(None, definition)
    args = dict(user_id="a", idempotency_key="k", input={})
    with pytest.raises(UnknownTaskType):
        await api.accept(task_type="missing", **args)
    with pytest.raises(ValidationError):
        await api.accept(task_type="echo", **{**args, "idempotency_key": "bad key"})
    definition.denied = True
    with pytest.raises(Unauthorized):
        await api.accept(task_type="echo", **args)


def test_postgres_admission(monkeypatch):
    dsn = os.environ.get("TEST_EMPTY_TASK_POSTGRES_URL")
    if not dsn:
        pytest.skip("Requires a disposable database without ai_read_app")
    url = SecretStr(dsn)
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(exercise(url, monkeypatch))


async def exercise(url, monkeypatch):
    with pytest.raises(AppSchemaMismatch):
        async with open_app_pool(url):
            pytest.fail("No implicit migration")
    await asyncio.gather(migrate_app(url), migrate_app(url))
    definition = Definition()
    user = uuid4().hex
    args = dict(
        user_id=user,
        task_type="echo",
        idempotency_key="a",
        input={"text": "中文", "nested": [1, False, 1.0, -0.0]},
    )
    async with open_app_pool(url) as pool, open_app_pool(url) as other:
        apis = [service(pool, definition), service(other, definition)]
        api = apis[0]
        results = await asyncio.gather(*(apis[i % 2].accept(**args) for i in range(32)))
        original = results[0]
        assert all(task == original for task in results)
        assert original.submission_status is SubmissionStatus.PENDING
        assert original.input == args["input"]
        assert original.task_id != original.run_id
        reorder = dict(reversed(list(args["input"].items())))
        assert await api.accept(**{**args, "input": reorder}) == original
        for diff in (
            {"task_type": "other"},
            {"input": {"text": "中文", "nested": [True, False, 1.0, -0.0]}},
        ):
            with pytest.raises(TaskConflict):
                await api.accept(**{**args, **diff})

        peer = await api.accept(**{**args, "user_id": "another"})
        assert peer.task_id != original.task_id and peer.run_id != original.run_id
        with pytest.raises(TaskNotFound):
            await api.get(user_id="another", task_id=original.task_id)
        definition.denied = True
        with pytest.raises(Unauthorized):
            await api.accept(**args)
        with pytest.raises(Unauthorized):
            await api.get(user_id=user, task_id=original.task_id)
        definition.denied = False

        race = await asyncio.gather(
            *(
                apis[i % 2].accept(
                    **{**args, "idempotency_key": "b", "input": {"text": str(i)}}
                )
                for i in range(12)
            ),
            return_exceptions=True,
        )
        assert sum(isinstance(value, TaskConflict) for value in race) == 11
        assert sum(not isinstance(value, Exception) for value in race) == 1

        with monkeypatch.context() as patch:
            ids = iter([uuid4().hex, original.run_id])
            patch.setattr(tasks, "new_ulid", lambda: next(ids))
            with pytest.raises(UniqueViolation):
                await api.accept(**{**args, "idempotency_key": "c"})
        async with pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT count(*) FROM ai_read_app.tasks WHERE user_id=%s", (user,)
            )
            assert await cursor.fetchone() == (2,)
        regenerated = await api.accept(**{**args, "idempotency_key": "c"})
        assert (
            regenerated.task_id != original.task_id
            and regenerated.run_id != original.run_id
        )
    with pytest.raises(PoolClosed):
        await api.get(user_id=user, task_id=original.task_id)

    await migrate_app(url)
    async with open_app_pool(url) as reopened:
        api = service(reopened, definition)
        assert await api.get(user_id=user, task_id=original.task_id) == original
        assert await api.accept(**args) == original
        upgraded = Definition()
        upgraded.workflow = Echo()
        upgraded.workflow.identity = WorkflowIdentity(name="echo", version="2")
        newer = service(reopened, upgraded)
        assert await newer.accept(**args) == original
        fresh = await newer.accept(**{**args, "idempotency_key": "d"})
        assert fresh.workflow_identity == upgraded.workflow.identity
        async with reopened.connection() as conn:
            await conn.execute(
                "UPDATE ai_read_app.tasks SET input='{}' WHERE task_id=%s",
                (original.task_id,),
            )
        with pytest.raises(ValidationError):
            await api.get(user_id=user, task_id=original.task_id)
        async with reopened.connection() as conn:
            await conn.execute("UPDATE ai_read_app.schema_version SET version=99")
    with pytest.raises(AppSchemaMismatch):
        await migrate_app(url)
    with pytest.raises(AppSchemaMismatch):
        async with open_app_pool(url):
            pytest.fail("Do not open an incompatible schema")
