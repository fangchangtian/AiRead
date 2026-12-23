import asyncio
import os

import httpx
import pytest
from pydantic import SecretStr

from ai_read_harness.scheduler import SchedulerConfig
from ai_read_harness.storage.postgres import PostgresStore
from app.bootstrap.api import create_app
from app.bootstrap.tasks import TaskBindings
from app.config import Settings
from app.infrastructure.postgres.database import migrate_app, AppSchemaMismatch
from .test_handoff import Ordered, Execute, registry_for


def client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


BODY = {"task_type": "echo", "input": {"session": "book", "text": "hello"}}
HEADERS = {"X-User-Id": "alice", "Idempotency-Key": "key"}


@pytest.mark.parametrize("development,status", [(False, 401), (True, 503)])
async def test_disabled_api(development, status):
    app = create_app(
        Settings(_env_file=None, app_database_url=None, app_dev_auth=development)
    )
    assert "/tasks" in app.openapi()["paths"]
    async with app.router.lifespan_context(app), client(app) as http:
        response = await http.post("/tasks", headers=HEADERS, json=BODY)
        assert response.status_code == status
        assert response.json()["data"] is None


def test_task_api_postgres():
    dsn = os.environ.get("TEST_HTTP_TASK_POSTGRES_URL")
    if not dsn:
        pytest.skip("Requires a disposable empty API database")
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(exercise(dsn))


class Blocking(Execute):
    def __init__(self):
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def run(self, input, *, context):
        if input.text == "wait":
            self.started.set()
            await self.release.wait()
        return await super().run(input, context=context)


async def exercise(dsn):
    definition = Ordered()
    workflow = definition.workflow = Blocking()
    bindings = TaskBindings(
        registry=registry_for(workflow),
        definitions={"echo": definition},
        scheduler=SchedulerConfig(poll_interval_seconds=0.03),
    )
    app = create_app(
        Settings(_env_file=None, app_dev_auth=True, app_database_url=dsn),
        task_bindings=bindings,
    )
    async with PostgresStore.connect(dsn) as store:
        await store.migrate()
    with pytest.raises(AppSchemaMismatch):
        async with app.router.lifespan_context(app):
            pytest.fail("Unexpected implicit migration")
    assert not hasattr(app.state, "harness_store")
    await migrate_app(SecretStr(dsn))
    async with client(app) as http:

        async def submit(text):
            response = await http.post(
                "/tasks",
                headers={**HEADERS, "Idempotency-Key": text},
                json={"task_type": "echo", "input": {"session": "book", "text": text}},
            )
            assert response.status_code == 202, response.text
            receipt = response.json()["data"]
            assert set(receipt) == {"task_id"}
            assert response.headers["location"] == "/tasks/" + receipt["task_id"]
            return response.headers["location"]

        async def wait(path, status):
            async with asyncio.timeout(10):
                while True:
                    response = await http.get(path, headers=HEADERS)
                    assert response.status_code == 200, response.text
                    assert response.headers["cache-control"] == "no-store"
                    data = response.json()["data"]
                    assert not set(data).intersection(
                        {"input", "run_id", "submission_json", "user_id"}
                    )
                    if data["status"] == status:
                        return data
                    await asyncio.sleep(0.03)

        async with app.router.lifespan_context(app):
            runtime = app.state.task_runtime
            assert (
                await http.post("/tasks", headers={"X-User-Id": "a"}, json=BODY)
            ).status_code == 422
            assert (
                await http.post(
                    "/tasks", headers=HEADERS, json={**BODY, "user_id": "bob"}
                )
            ).status_code == 422
            assert (
                await http.post(
                    "/tasks", headers=HEADERS, json={**BODY, "task_type": "missing"}
                )
            ).status_code == 422
            path = await submit("hello")
            assert await submit("hello") == path
            conflict = await http.post(
                "/tasks",
                headers={**HEADERS, "Idempotency-Key": "hello"},
                json={**BODY, "input": {"text": "changed", "session": "book"}},
            )
            assert conflict.status_code == 409
            assert (
                await http.get(path, headers={"X-User-Id": "bob"})
            ).status_code == 404
            assert (
                await http.post(path + "/cancel", headers={"X-User-Id": "bob"})
            ).status_code == 404
            assert (await wait(path, "succeeded"))["result"] == {"text": "hello"}
            assert workflow.calls == ["hello"]
            stopped = await wait(await submit("stop"), "stopped")
            assert stopped["stopped"]["usage"]["total_tokens"] == 3
            assert stopped["result"] is None
            failed = await wait(await submit("fail"), "failed")
            assert failed["error_code"] == "TASK_FAILED" and "hidden" not in str(failed)
            active = await submit("wait")
            await asyncio.wait_for(workflow.started.wait(), 10)
            await wait(active, "running")
            queued = await submit("queued")
            for target in (queued, active):
                response = await http.post(target + "/cancel", headers=HEADERS)
                assert response.status_code == 202
                await wait(target, "cancelled")
            workflow.release.set()
        assert runtime.poller.done() and not hasattr(app.state, "task_runtime")
        assert (await http.get(path, headers=HEADERS)).status_code == 503
        async with app.router.lifespan_context(app):
            assert app.state.task_runtime is not runtime
            assert (await wait(path, "succeeded"))["result"] == {"text": "hello"}
            assert workflow.calls.count("hello") == 1
