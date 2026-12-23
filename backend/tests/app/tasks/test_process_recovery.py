"""Exercise real HTTP and the default PostgreSQL lease across App process deaths."""

import asyncio
import multiprocessing
import os
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from unittest.mock import patch

import httpx
import psycopg
import pytest
import uvicorn
from pydantic import SecretStr

from ai_read_harness.scheduler import SchedulerConfig
from ai_read_harness.storage.postgres import PostgresStore
from app.bootstrap.api import create_app
from app.bootstrap.tasks import TaskBindings
from app.config import Settings
from app.infrastructure.postgres.database import migrate_app
from app.infrastructure.postgres.tasks import PostgresTaskRepository
from .test_handoff import Execute, Ordered, registry_for
from .test_http import BODY, HEADERS


async def initialize(dsn):
    async with PostgresStore.connect(dsn) as store:
        await store.migrate()
    await migrate_app(SecretStr(dsn))


def serve(directory, stage):
    dsn = os.environ["TEST_TASK_RECOVERY_POSTGRES_URL"]

    async def pause(point):
        if point == stage:
            (directory / "paused").touch()
            await asyncio.Event().wait()

    class Definition(Ordered):
        async def prepare_input(self, task):
            await pause("accepted")
            return await super().prepare_input(task)

    class Workflow(Execute):
        async def record(self, method):
            async with await psycopg.AsyncConnection.connect(dsn) as conn:
                await conn.execute("INSERT INTO calls VALUES (%s)", (method,))

        async def run(self, input, *, context):
            await self.record("run")
            await pause("running")
            return input

        async def resume(self, input, *, context):
            await self.record("resume")
            return input

    async def publish(conn, task):
        await conn.execute(
            "INSERT INTO history VALUES (%s, %s)", (task.task_id, task.result["text"])
        )
        await pause("publishing")

    original = PostgresTaskRepository.advance

    async def advance(repo, previous, updated):
        # Leave the Run durable but the App acknowledgement uncommitted.
        if previous.submission_status != updated.submission_status:
            await pause("running")
        saved = await original(repo, previous, updated)
        if saved and updated.delivery_status == "delivered":
            await pause("published")
        return saved

    definition = Definition()
    definition.workflow = Workflow()
    app = create_app(
        Settings(_env_file=None, app_dev_auth=True, app_database_url=dsn),
        task_bindings=TaskBindings(
            registry=registry_for(definition.workflow),
            definitions={"echo": definition},
            writers={"echo": publish},
            scheduler=SchedulerConfig(poll_interval_seconds=0.05),
        ),
    )

    with patch.object(PostgresTaskRepository, "advance", advance):
        run_server(app, directory)


def run_server(app, directory):
    async def start(sock):
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="warning", ws="none", lifespan="on")
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        while not task.done():
            if server.started:
                port = directory / "port"
                if not port.exists():
                    (directory / "ready").write_text(str(sock.getsockname()[1]))
                    (directory / "ready").rename(port)
                if (directory / "stop").exists():
                    server.should_exit = True
                    break
            await asyncio.sleep(0.03)
        await task
        assert not hasattr(app.state, "task_runtime")

    with (
        socket.socket() as sock,
        asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner,
    ):
        sock.bind(("127.0.0.1", 0))
        runner.run(start(sock))


def wait(check, seconds=20):
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, f"Timed out waiting for {check}"
        time.sleep(0.05)


@contextmanager
def instance(root, stage, *, crash=True, target=serve):
    directory = root / stage
    directory.mkdir()
    child = multiprocessing.get_context("spawn").Process(
        target=target, args=(directory, stage)
    )
    child.start()
    try:
        port = directory / "port"
        wait(lambda: port.exists() or not child.is_alive(), 45)
        assert child.is_alive(), child.exitcode
        with httpx.Client(
            base_url=f"http://127.0.0.1:{port.read_text()}",
            headers=HEADERS,
            trust_env=False,
        ) as client:
            yield client
            assert child.is_alive()
            if crash:
                child.kill()
            else:
                (directory / "stop").touch()
            child.join(20)
            assert not child.is_alive()
            assert (child.exitcode != 0) == crash
    finally:
        if child.is_alive():
            child.kill()
            child.join()
        child.close()


def submit(client, key="key"):
    response = client.post("/tasks", json=BODY, headers={"Idempotency-Key": key})
    assert response.status_code == 202, response.text
    return response.headers["location"]


def snapshot(client, path):
    response = client.get(path)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_task_process_recovery(tmp_path):
    dsn = os.getenv("TEST_TASK_RECOVERY_POSTGRES_URL")
    if not dsn:
        pytest.skip("Requires a separate empty disposable task recovery database")
    with psycopg.connect(dsn, autocommit=True) as db:
        assert not db.execute(
            "SELECT 1 FROM pg_namespace WHERE nspname IN ('harness','ai_read_app')"
        ).fetchall()
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            runner.run(initialize(dsn))
        # Deliberately no uniqueness constraint masking duplicate publication.
        db.execute("CREATE TABLE history(task_id text, answer text)")
        db.execute("CREATE TABLE calls(method text)")
        exercise(db, tmp_path)


def exercise(db, root):
    def rows(sql):
        return db.execute(sql).fetchall()

    tasks = "SELECT task_id, run_id FROM ai_read_app.tasks"
    runs = "SELECT run_id, deadline_at FROM harness.runs"
    with instance(root, "accepted") as client:
        path = submit(client)
        wait((root / "accepted/paused").exists)
        [(task_id, run_id)] = rows(tasks)
        assert path == "/tasks/" + task_id
        assert not rows(runs)

    with instance(root, "running") as client:
        wait((root / "running/paused").exists)
        wait(lambda: rows("SELECT method FROM calls") == [("run",)])
        assert submit(client) == path
        assert rows("SELECT submission_status FROM ai_read_app.tasks") == [("pending",)]
        [(actual, deadline)] = rows(runs)
        assert actual == run_id and deadline is not None
        assert snapshot(client, path)["result"] is None

    with instance(root, "publishing") as client:
        wait((root / "publishing/paused").exists, 65)
        data = snapshot(client, path)
        assert data["status"] == "finalizing" and data["result"] is None
        assert not rows("SELECT * FROM history")

    assert not rows("SELECT * FROM history")
    assert rows("SELECT delivery_status FROM ai_read_app.tasks") == [("pending",)]
    with instance(root, "published") as client:
        wait((root / "published/paused").exists)
        delivered = snapshot(client, path)
        assert delivered["status"] == "succeeded"
        assert delivered["result"] == {"text": "hello"}

    with (
        instance(root, "first", crash=False) as first,
        instance(root, "second", crash=False) as second,
        ThreadPoolExecutor(max_workers=4) as pool,
    ):
        assert set(pool.map(submit, [first, second] * 4)) == {path}
        for client in (first, second):
            assert snapshot(client, path) == delivered
            assert client.get(path, headers={"X-User-Id": "bob"}).status_code == 404

        assert rows(tasks) == [(task_id, run_id)]
        assert rows(runs) == [(run_id, deadline)]
        assert rows("SELECT outcome FROM harness.run_attempts ORDER BY attempt") == [
            ("ownership_lost",),
            ("finished",),
        ]
        assert rows("SELECT method FROM calls ORDER BY method") == [
            ("resume",),
            ("run",),
        ]
        assert rows("SELECT * FROM history") == [(task_id, "hello")]

        # Race a brand new admission as well as replaying the recovered one.
        paths = set(pool.map(submit, [first, second] * 4, ["new"] * 8))
        assert len(paths) == 1 and path not in paths
        new_path = paths.pop()
        wait(lambda: snapshot(second, new_path)["status"] == "succeeded")
        assert snapshot(first, new_path)["result"] == {"text": "hello"}

    assert len(rows(tasks)) == len(rows(runs)) == 2
    assert rows("SELECT method FROM calls ORDER BY method") == [
        ("resume",),
        ("run",),
        ("run",),
    ]
    assert sorted(rows("SELECT * FROM history")) == sorted(
        [(task_id, "hello"), (new_path.split("/")[-1], "hello")]
    )
