import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest
from ai_read_harness.checkpoints.state import AgentState, ToolCall, ToolResult
from ai_read_harness.models import (
    InputTokenCount,
)
from ai_read_harness.rag.types import RankedEvidence, RetrievedChunk
from ai_read_harness.run.context import RunContext
from ai_read_harness.runtime.lifecycle import (
    InvalidRunTransition,
    RunStatus,
    validate_transition,
)
from ai_read_harness.runtime.runner import RunRunner
from ai_read_harness.tools import ToolBinding, ToolExecutor, ToolRegistry
from fastapi import FastAPI
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from redis.asyncio import Redis
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.bootstrap import api
from app.bootstrap import reading as reading_bootstrap
from app.bootstrap.run_dispatch import consume_dispatch
from app.bootstrap.run_worker import build_reading_worker, run_worker
from app.core.settings import APP_ROOT
from app.gateway.http import install_api
from app.gateway.routers import runs as run_routes
from app.gateway.routers.reading import get_reading_chat, get_reading_service
from app.gateway.routers.reading import router as reading_router
from app.gateway.routers.runs import router
from app.infra.queue.run_stream import RunStreamPublisher
from app.infra.queue.stream_consumer import RedisStreamConsumer
from app.modules.reading.citations import CitationCheck, EvidenceTable
from app.modules.reading.repository import ReadingSession
from app.modules.reading.retrieval import HybridSearchResult
from app.modules.reading.service import ReadingService, ReadingSessionNotFound
from app.modules.reading.state import CompletedTurn, ReadingCheckpoints
from app.modules.runs.execution import RunExecution
from app.modules.runs.outbox import RunOutboxDispatcher, RunPublishError
from app.modules.runs.repository import (
    AgentRun,
    AgentRunEvent,
    AgentRunOutbox,
    RunLeaseLost,
    RunRepository,
)
from app.modules.runs.worker import RunWorker


def test_run_transition_and_state_contract():
    validate_transition(RunStatus.QUEUED, RunStatus.RUNNING)
    validate_transition(RunStatus.QUEUED, RunStatus.CANCELLED)
    for target in (RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED, RunStatus.TIMED_OUT):
        validate_transition(RunStatus.RUNNING, target)
        with pytest.raises(InvalidRunTransition):
            validate_transition(target, RunStatus.RUNNING)
    with pytest.raises(InvalidRunTransition):
        validate_transition(RunStatus.QUEUED, RunStatus.COMPLETED)
    state = AgentState(
        step="tool_done",
        tool_results=(ToolResult(call=ToolCall(call_id="call-1", name="lookup"), output=None),),
    )
    assert AgentState.model_validate_json(state.model_dump_json()) == state


@pytest.fixture
async def run_database():
    url = os.getenv("TEST_RUN_POSTGRES_URL")
    if not url:
        pytest.skip("set TEST_RUN_POSTGRES_URL to an isolated writable PostgreSQL database")
    schema = f"run_test_{uuid4().hex}"
    admin = create_async_engine(url)
    scoped = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    migrations = APP_ROOT / "migrations"
    try:
        async with admin.begin() as db:
            await db.execute(text(f"CREATE SCHEMA {schema}"))
        async with scoped.begin() as db:
            for name in ("008_agent_runs.sql", "009_agent_run_outbox.sql"):
                sql = (migrations / name).read_text(encoding="utf-8").replace("public.", "")
                for statement in sql.split(";"):
                    if statement.strip() not in {"", "BEGIN", "COMMIT"}:
                        await db.execute(text(statement))
        yield async_sessionmaker(scoped, expire_on_commit=False)
    finally:
        await scoped.dispose()
        async with admin.begin() as db:
            await db.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await admin.dispose()


async def make_run(repo, key):
    run, _ = await repo.create("reader", key, "reading:session", "reading", {"question": "q"}, "v1")
    return run


def make_worker(repo, execute, *, timeout=4):
    return RunWorker(repo, RunRunner(), execute, workflow="reading", config_version="v1",
                     timeout_seconds=timeout, poll_seconds=0.01)


async def test_run_api_idempotency_events_and_ownership(run_database):
    repo = RunRepository(run_database, dispatch_enabled=True)
    app = FastAPI()
    install_api(app)
    app.include_router(router)
    app.state.run_repository = repo
    app.state.run_config_version = "v1"
    reading = SimpleNamespace(authorize_session=AsyncMock())
    app.dependency_overrides[get_reading_service] = lambda: reading
    app.dependency_overrides[get_reading_chat] = object
    headers = {"X-User-Id": "reader", "Idempotency-Key": "same-run"}
    body = {"session_id": str(uuid4()), "turn_id": str(uuid4()), "question": "如何理解这段？"}

    async def execute(run, execution):
        await execution.checkpoint("answer")
        return {"answer": "answer"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        first, repeat = await asyncio.gather(*[
            client.post("/api/v1/runs", headers=headers, json=body) for _ in range(2)
        ])
        assert {first.status_code, repeat.status_code} == {200, 202}
        run_id = first.json()["data"]["run_id"]
        assert repeat.json()["data"]["run_id"] == run_id
        async with run_database() as db:
            dispatch = (await db.scalars(select(AgentRunOutbox))).one()
        assert (str(dispatch.run_id), dispatch.generation, dispatch.published_at) == (run_id, 0, None)
        conflict = await client.post("/api/v1/runs", headers=headers, json=body | {"question": "different"})
        assert (conflict.status_code, conflict.json()["code"]) == (409, "RUN_IDEMPOTENCY_CONFLICT")
        assert await make_worker(repo, execute).run_one()
        path = f"/api/v1/runs/{run_id}"
        result = (await client.get(path, headers=headers)).json()["data"]
        assert (result["status"], result["result"]) == ("completed", {"answer": "answer"})
        first_page = (await client.get(f"{path}/events?limit=2", headers=headers)).json()["data"]
        rest = (await client.get(f"{path}/events?after={first_page['next_after']}", headers=headers)).json()["data"]
        events = first_page["events"] + rest["events"]
        assert [(e["sequence"], e["type"]) for e in events] == [
            (1, "queued"), (2, "running"), (3, "checkpoint_saved"), (4, "completed"),
        ]
        for method, suffix in (("GET", ""), ("GET", "/events"), ("POST", "/cancel")):
            denied = await client.request(method, path + suffix, headers={"X-User-Id": "other"})
            assert (denied.status_code, denied.json()["code"]) == (404, "RUN_NOT_FOUND")
        unchanged = await client.post(f"{path}/cancel", headers=headers)
        assert unchanged.json()["data"]["status"] == "completed"


async def test_run_sse_replays_json_events_and_resumes_by_header(run_database, monkeypatch):
    monkeypatch.setattr(run_routes, "_STREAM_BATCH_SIZE", 2)
    repo = RunRepository(run_database)
    run = await make_run(repo, "stream-replay")

    async def execute(run, execution):
        await execution.checkpoint("review")
        return {"answer": "saved"}

    assert await make_worker(repo, execute).run_one()
    app = FastAPI()
    install_api(app)
    app.include_router(router)
    app.state.run_repository = repo
    path = f"/api/v1/runs/{run.id}/events"
    headers = {"X-User-Id": "reader"}

    def frames(response):
        result = []
        for frame in response.text.strip().split("\n\n"):
            event_id, data = frame.splitlines()
            event = json.loads(data.removeprefix("data: "))
            assert event_id == f"id: {event['sequence']}"
            result.append(event)
        return result

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        page = (await client.get(path, headers=headers)).json()["data"]["events"]
        entire_stream = await client.get(f"{path}/stream", headers=headers)
        assert entire_stream.status_code == 200
        assert entire_stream.headers["content-type"].startswith("text/event-stream")
        assert entire_stream.headers["x-accel-buffering"] == "no"
        assert "X-Request-Id" in entire_stream.headers
        assert frames(entire_stream) == page
        assert frames(await client.get(f"{path}/stream?after=1", headers=headers)) == page[1:]
        resumed = await client.get(f"{path}/stream?after=1", headers=headers | {"Last-Event-ID": "2"})
        assert frames(resumed) == page[2:]

        terminal = await client.get(f"{path}/stream", headers=headers | {"Last-Event-ID": str(page[-1]["sequence"])})
        assert terminal.status_code == 204 and not terminal.content
        denied = await client.get(f"{path}/stream", headers={"X-User-Id": "other"})
        assert (denied.status_code, denied.json()["code"]) == (404, "RUN_NOT_FOUND")
        future = await client.get(f"{path}/stream?after=99", headers=headers)
        assert (future.status_code, future.json()["code"]) == (422, "RUN_EVENT_CURSOR_INVALID")
        invalid = await client.get(f"{path}/stream", headers=headers | {"Last-Event-ID": "not-a-sequence"})
        assert invalid.status_code == 422


@pytest.mark.parametrize("finish", ["disconnect", "terminal"])
async def test_run_sse_live_keepalive_and_releases_capacity(run_database, monkeypatch, finish):
    slots = asyncio.BoundedSemaphore(1)
    monkeypatch.setattr(run_routes, "_stream_slots", slots)
    monkeypatch.setattr(run_routes, "_STREAM_POLL_SECONDS", 0.01)
    repo = RunRepository(run_database)
    run = await make_run(repo, "live-subscription")
    app = FastAPI()
    install_api(app)
    app.include_router(router)
    app.state.run_repository = repo
    path = f"/api/v1/runs/{run.id}/events/stream"
    incoming, outgoing = asyncio.Queue(), asyncio.Queue()
    incoming.put_nowait({"type": "http.request", "body": b""})
    scope = {"type": "http", "asgi": {"spec_version": "2.3"}, "method": "GET", "path": path,
             "query_string": b"after=1", "headers": [(b"x-user-id", b"reader")]}
    task = asyncio.create_task(app(scope, incoming.get, outgoing.put))
    try:
        async with asyncio.timeout(3):
            assert (await outgoing.get())["status"] == 200
            assert (await outgoing.get())["body"] == b": keepalive\n\n"
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                capped = await client.get(path, headers={"X-User-Id": "reader"})
                assert (capped.status_code, capped.json()["code"]) == (503, "RUN_EVENT_STREAM_BUSY")
            if finish == "terminal":
                await repo.cancel("reader", run.id)
                assert json.loads((await outgoing.get())["body"].split(b"data: ")[1])["type"] == "cancel_requested"
                assert json.loads((await outgoing.get())["body"].split(b"data: ")[1])["type"] == "cancelled"
                assert not (await outgoing.get())["more_body"]
            else:
                incoming.put_nowait({"type": "http.disconnect"})
            await task
            assert not slots.locked()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_outbox_insert_failure_rolls_back_run_and_event(run_database):
    async with run_database.begin() as db:
        await db.execute(text("ALTER TABLE agent_run_outbox ADD CONSTRAINT reject_dispatch CHECK (generation > 0)"))
    repo = RunRepository(run_database, dispatch_enabled=True)
    with pytest.raises(SQLAlchemyError):
        await make_run(repo, "outbox-rollback")
    async with run_database() as db:
        for model in (AgentRun, AgentRunEvent, AgentRunOutbox):
            assert (await db.scalars(select(model))).all() == []


async def test_outbox_republishes_after_dispatcher_stops_before_commit(run_database):
    repo = RunRepository(run_database, dispatch_enabled=True)
    run = await make_run(repo, "dispatch-commit-lost")
    messages = []

    async def publish_and_stop(dispatch_id, run_id):
        messages.append((dispatch_id, run_id))
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await RunOutboxDispatcher(run_database, publish_and_stop).dispatch_one()

    async def publish(dispatch_id, run_id):
        messages.append((dispatch_id, run_id))
        return "1-0"

    restarted = RunOutboxDispatcher(run_database, publish)
    assert await restarted.dispatch_one()
    assert not await restarted.dispatch_one()
    assert len(messages) == 2 and messages[0] == messages[1]

    execute = AsyncMock(return_value={"answer": "once"})
    worker = make_worker(repo, execute)
    assert await worker.run_dispatched(*messages[0])
    assert not await worker.run_dispatched(*messages[1])
    execute.assert_awaited_once()
    result = await repo.get("reader", run.id)
    assert (result.status, result.attempt, result.result) == ("completed", 1, {"answer": "once"})


async def test_dispatcher_defers_retry_when_broker_unavailable(run_database):
    repo = RunRepository(run_database, dispatch_enabled=True)
    await make_run(repo, "dispatcher-retry")
    publisher = AsyncMock(side_effect=RunPublishError())
    dispatcher = RunOutboxDispatcher(run_database, publisher)
    assert await dispatcher.dispatch_one()
    assert not await dispatcher.dispatch_one()
    async with run_database.begin() as db:
        outbox = (await db.scalars(select(AgentRunOutbox))).one()
        assert (outbox.published_at, outbox.publish_attempts) == (None, 1)
        outbox.available_at = func.now() - timedelta(seconds=10)
    publisher.side_effect = None
    publisher.return_value = "2-0"
    assert await dispatcher.dispatch_one()
    async with run_database() as db:
        outbox = (await db.scalars(select(AgentRunOutbox))).one()
    assert outbox.published_at is not None and outbox.publish_attempts == 2


async def test_real_redis_recovers_both_publish_windows_without_double_execution(run_database):
    redis_url = os.getenv("TEST_INGEST_REDIS_URL")
    if not redis_url:
        pytest.skip("set TEST_INGEST_REDIS_URL to an isolated writable Redis endpoint")
    stream = f"test_run_outbox_{uuid4().hex}"
    publisher = RunStreamPublisher(redis_url, stream)
    consumer = RedisStreamConsumer(redis_url=redis_url, stream=stream, group=stream, consumer_name="test")
    try:
        await consumer.start()
        repo = RunRepository(run_database, dispatch_enabled=True)
        run = await make_run(repo, "before-first-publish")
        # No dispatcher ran in the API process. A separate dispatcher can publish the committed row later.
        assert await consumer.read_new(block_ms=None) == []

        async def publish_then_stop(dispatch_id, run_id):
            await publisher.publish(dispatch_id, run_id)
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await RunOutboxDispatcher(run_database, publish_then_stop).dispatch_one()
        assert await RunOutboxDispatcher(run_database, publisher.publish).dispatch_one()
        messages = await consumer.read_new(count=2, block_ms=None)
        assert len(messages) == 2 and messages[0].id != messages[1].id
        assert messages[0].fields == messages[1].fields

        execute = AsyncMock(return_value={"answer": "once"})
        worker = make_worker(repo, execute)
        for message in messages:
            await consume_dispatch(consumer, worker, message)
        execute.assert_awaited_once()
        result = await repo.get("reader", run.id)
        assert (result.status, result.attempt) == ("completed", 1)
        async with Redis.from_url(redis_url, protocol=2) as control:
            assert (await control.xpending(stream, stream))["pending"] == 0
    finally:
        await consumer.aclose()
        await publisher.aclose()
        async with Redis.from_url(redis_url, protocol=2) as control:
            await control.delete(stream)


async def test_sweeper_backfills_republishes_and_fences_old_generation(run_database):
    repo = RunRepository(run_database)
    other = RunRepository(run_database)
    run = await make_run(repo, "legacy-queued")
    repair_after = timedelta(seconds=30)
    sweep = await asyncio.gather(*[
        item.schedule_dispatches("reading", repair_after=repair_after) for item in (repo, other)
    ])
    assert sum(sweep) == 1
    async with run_database.begin() as db:
        first = (await db.scalars(select(AgentRunOutbox))).one()
        first.published_at = func.now() - timedelta(minutes=1)
    assert await other.schedule_dispatches("reading", repair_after=repair_after) == 1
    async with run_database() as db:
        retry = (await db.scalars(select(AgentRunOutbox))).one()
    assert (retry.id, retry.published_at) == (first.id, None)

    lease = timedelta(seconds=10)
    first_claim = await repo.claim("reading", "v1", lease, dispatch=(first.id, run.id))
    assert first_claim.attempt == 1
    await expire_lease(run_database, run.id)
    assert await repo.claim("reading", "v1", lease, dispatch=(first.id, run.id)) is None
    assert await other.schedule_dispatches("reading", repair_after=repair_after) == 1
    async with run_database() as db:
        resumed = (await db.scalars(select(AgentRunOutbox).where(AgentRunOutbox.generation == 1))).one()
    recovered = await other.claim("reading", "v1", lease, dispatch=(resumed.id, run.id))
    assert (recovered.id, recovered.attempt) == (run.id, 2)
    assert await repo.claim("reading", "v1", lease, dispatch=(resumed.id, run.id)) is None


async def expire_lease(sessions, run_id, *, seconds_ago=0):
    async with sessions.begin() as db:
        await db.execute(update(AgentRun).where(AgentRun.id == run_id).values(
            lease_until=func.now() - timedelta(seconds=seconds_ago),
        ))


async def test_checkpoint_recovery_reuses_result_and_fences_old_worker(run_database):
    repo = RunRepository(run_database)
    run = await make_run(repo, "recovery")
    tool = AsyncMock(return_value={"text": "book"})

    async def lookup(call, context):
        return await tool()

    registry = ToolRegistry()
    registry.register(ToolBinding(source="local", name="lookup", description="Look up a book",
                                  input_schema={"type": "object"}, handler=lookup))

    async def execute(run, execution):
        view = registry.view(execution.context, allowed_names=["local__lookup"])
        saved = await execution.execute_tool(
            ToolExecutor(view, default_timeout_seconds=1), call_id="call-1", name="local__lookup",
            arguments={}, step="tool", next_step="model",
        )
        return {"answer": saved.output}

    claimed = await repo.claim("reading", "v1", timedelta(minutes=1))
    context = RunContext(run.thread_id, str(run.id), None, "v1")
    first_execution = RunExecution(repo, claimed, context)
    await execute(claimed, first_execution)
    # Simulate process loss after the tool result commits and before the run finishes.
    await expire_lease(run_database, run.id)
    restarted = RunRepository(run_database)
    assert await make_worker(restarted, execute).run_one()
    finished = await restarted.get("reader", run.id)
    assert (finished.status, finished.attempt, finished.result) == ("completed", 2, {"answer": {"text": "book"}})
    tool.assert_awaited_once()
    with pytest.raises(RunLeaseLost):
        await first_execution.checkpoint("late")
    isolated = await make_run(restarted, "other")
    assert isolated.thread_id == run.thread_id
    assert isolated.checkpoint == AgentState().model_dump(mode="json")


@pytest.fixture(params=["legacy", "graph"])
async def agent_graph_pool(request, run_database):
    if request.param == "legacy":
        yield None
        return
    async with run_database() as session:
        schema = await session.scalar(text("SELECT current_schema()"))
    url = os.environ["TEST_RUN_POSTGRES_URL"].replace("postgresql+asyncpg://", "postgresql://", 1)
    async with AsyncConnectionPool(url, open=False, kwargs={
        "options": f"-c search_path={schema}", "autocommit": True, "row_factory": dict_row,
    }) as pool:
        await AsyncPostgresSaver(pool).setup()
        yield pool


async def test_concurrent_workers_claim_one_attempt(run_database):
    repositories = [RunRepository(run_database), RunRepository(run_database)]
    run = await make_run(repositories[0], "claim-race")
    claims = await asyncio.gather(*[
        repo.claim("reading", "v1", timedelta(minutes=1)) for repo in repositories
    ])
    assert [(claim.id, claim.attempt) for claim in claims if claim is not None] == [(run.id, 1)]


async def test_heartbeat_and_takeover_fence_old_attempt(run_database):
    repo = RunRepository(run_database)
    run = await make_run(repo, "heartbeat")
    lease = timedelta(seconds=3)
    first = await repo.claim("reading", "v1", lease)
    assert not await repo.renew_lease(run.id, first.attempt, lease)
    assert (await repo.get("reader", run.id)).lease_until > first.lease_until
    assert await repo.claim("reading", "v1", lease) is None
    await expire_lease(run_database, run.id)
    stale, second = await asyncio.gather(
        repo.renew_lease(run.id, first.attempt, lease),
        repo.claim("reading", "v1", lease),
        return_exceptions=True,
    )
    assert isinstance(stale, RunLeaseLost)
    if second is None:
        second = await repo.claim("reading", "v1", lease)
    assert (second.id, second.attempt) == (run.id, 2)


async def test_heartbeat_storage_error_interrupts_attempt(run_database, monkeypatch):
    repo = RunRepository(run_database)
    run = await make_run(repo, "heartbeat-storage-error")
    stopped = asyncio.Event()
    monkeypatch.setattr(repo, "renew_lease", AsyncMock(side_effect=SQLAlchemyError()))

    async def execute(run, execution):
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    worker = RunWorker(
        repo, RunRunner(), execute, workflow="reading", config_version="v1", timeout_seconds=4,
        poll_seconds=0.01, lease=timedelta(seconds=2), heartbeat_seconds=0.03,
    )
    assert await worker.run_one()
    assert stopped.is_set()
    failed_attempt = await repo.get("reader", run.id)
    assert (failed_attempt.status, failed_attempt.attempt, failed_attempt.result) == ("running", 1, None)


async def test_recovery_backoff_and_attempt_budget_survive_restart(run_database):
    lease = timedelta(seconds=5)
    backoff = timedelta(seconds=3)
    first = RunRepository(run_database, max_attempts=2, recovery_delay=backoff)
    run = await make_run(first, "attempt-budget")
    assert (await first.claim("reading", "v1", lease)).attempt == 1
    await expire_lease(run_database, run.id)

    restarted = RunRepository(run_database, max_attempts=2, recovery_delay=backoff)
    assert await restarted.claim("reading", "v1", lease) is None
    await expire_lease(run_database, run.id, seconds_ago=10)
    assert (await restarted.claim("reading", "v1", lease)).attempt == 2
    await expire_lease(run_database, run.id, seconds_ago=10)
    assert await restarted.claim("reading", "v1", lease) is None
    failed = await restarted.get("reader", run.id)
    assert (failed.status, failed.attempt, failed.error_code) == ("failed", 2, "RUN_ATTEMPTS_EXHAUSTED")
    events = await restarted.events("reader", run.id, after=0, limit=10)
    assert [event.type for event in events] == ["queued", "running", "resumed", "failed"]


async def test_checkpoint_unknown_outcome_and_version(run_database):
    repo = RunRepository(run_database)
    run = await make_run(repo, "unknown")
    claimed = await repo.claim("reading", "v1", timedelta(minutes=1))
    call = ToolCall(call_id="write", name="write")
    execution = RunExecution(repo, claimed, RunContext(run.thread_id, str(run.id), None, "v1"))
    assert await execution.prepare_tool(call, step="tool") is None
    await expire_lease(run_database, run.id)

    async def execute(run, current):
        await current.prepare_tool(call, step="tool")
        pytest.fail("A tool with an unknown outcome must not be invoked again")

    worker = make_worker(repo, execute)
    assert await worker.run_one()
    assert (await repo.get("reader", run.id)).error_code == "TOOL_OUTCOME_UNKNOWN"

    versioned = await make_run(repo, "bad-version")
    async with run_database.begin() as db:
        await db.execute(update(AgentRun).where(AgentRun.id == versioned.id).values(checkpoint={"version": 2}))
    assert await worker.run_one()
    assert (await repo.get("reader", versioned.id)).error_code == "INVALID_RUN_CHECKPOINT"


async def test_run_cancel_timeout_and_checkpoint_write_failure(run_database, monkeypatch):
    repo = RunRepository(run_database)
    queued = await make_run(repo, "queued")
    assert (await repo.cancel("reader", queued.id)).status == "cancelled"

    running = await make_run(repo, "running")
    started, release = asyncio.Event(), asyncio.Event()

    async def wait_for_cancellation(run, execution):
        started.set()
        await release.wait()
        return {"late": True}

    task = asyncio.create_task(make_worker(repo, wait_for_cancellation).run_one())
    await asyncio.wait_for(started.wait(), timeout=3)
    try:
        pending = await repo.cancel("reader", running.id)
        assert pending.status == "running" and pending.cancel_requested_at is not None
    finally:
        release.set()
        await task
    result = await repo.get("reader", running.id)
    assert (result.status, result.result) == ("cancelled", None)
    events = await repo.events("reader", running.id, after=0, limit=10)
    assert [event.type for event in events] == ["queued", "running", "cancel_requested", "cancelled"]

    slow = await make_run(repo, "slow")

    async def sleep(run, execution):
        await asyncio.sleep(30)

    assert await make_worker(repo, sleep, timeout=0.15).run_one()
    assert (await repo.get("reader", slow.id)).status == "timed_out"

    failure = await make_run(repo, "storage-failure")
    monkeypatch.setattr(repo, "save_checkpoint", AsyncMock(side_effect=SQLAlchemyError()))

    async def save(run, execution):
        await execution.checkpoint("model")

    assert await make_worker(repo, save).run_one()
    failed = await repo.get("reader", failure.id)
    assert (failed.status, failed.error_code, failed.checkpoint_revision) == (
        "failed", "RUN_CHECKPOINT_WRITE_FAILED", 0,
    )


@pytest.fixture
def reading_runtime(run_database, monkeypatch):
    @asynccontextmanager
    async def checkpointer():
        yield InMemorySaver()

    @asynccontextmanager
    async def retriever(*args):
        yield SimpleNamespace(retrieve=AsyncMock())

    storage = SimpleNamespace(start=AsyncMock(), aclose=AsyncMock())
    queue = SimpleNamespace(start=AsyncMock(), aclose=AsyncMock())
    locks = SimpleNamespace(dispose=AsyncMock())
    turn_id = uuid4()
    turn = SimpleNamespace(
        completed=SimpleNamespace(turn_id=turn_id, question="question", answer="answer", answer_format=None),
        citations=(),
    )
    reading_service = SimpleNamespace(
        authorize_session=AsyncMock(), load_skill_config=AsyncMock(), run_turn=AsyncMock(return_value=turn),
    )
    monkeypatch.setattr(reading_bootstrap.settings.retrieval, "qa_enabled", True)
    monkeypatch.setattr(reading_bootstrap.settings.llm, "reading_agent_enabled", False)
    monkeypatch.setattr(reading_bootstrap, "check_database", AsyncMock())
    monkeypatch.setattr(reading_bootstrap, "close_database", AsyncMock())
    monkeypatch.setattr(reading_bootstrap, "create_async_engine", lambda *a, **kw: locks)
    monkeypatch.setattr(reading_bootstrap, "open_checkpointer", checkpointer)
    monkeypatch.setattr(reading_bootstrap, "build_object_storage", lambda _: storage)
    monkeypatch.setattr(reading_bootstrap, "build_ingest_queue", lambda _: queue)
    monkeypatch.setattr(reading_bootstrap, "open_book_hybrid_retriever", retriever)
    monkeypatch.setattr(reading_bootstrap, "AsyncSessionFactory", run_database)
    monkeypatch.setattr(reading_bootstrap, "ReadingService", lambda *a, **kw: reading_service)
    return reading_service, turn


async def test_reading_runtime_selects_the_configured_agent_backend(reading_runtime, agent_graph_pool, monkeypatch):
    @asynccontextmanager
    async def checkpointer():
        yield AsyncPostgresSaver(agent_graph_pool) if agent_graph_pool is not None else InMemorySaver()

    monkeypatch.setattr(reading_bootstrap, "open_checkpointer", checkpointer)
    monkeypatch.setattr(reading_bootstrap.settings.llm, "chat_model", "deepseek-v4-flash")
    monkeypatch.setattr(reading_bootstrap.settings.llm, "reading_agent_enabled", True)
    monkeypatch.setattr(reading_bootstrap.settings.llm, "reading_agent_backend",
                        "langgraph" if agent_graph_pool is not None else "loop")

    async with reading_bootstrap.open_reading_runtime() as runtime:
        assert runtime.agent_model is not None
        assert runtime.agent_graph_pool is agent_graph_pool


@pytest.mark.parametrize("token_selection,long_history,persistent_memory", [
    (False, False, False), (True, False, False), (True, True, False), (True, True, True),
])
async def test_reading_context_preserves_visible_evidence_for_http_and_worker(
    run_database, monkeypatch, token_selection, long_history, persistent_memory,
):
    sessions = (uuid4(), uuid4())
    version = datetime.now(UTC), "index"
    short = RetrievedChunk("book", 1, 1.0, "逍遥游", (), 2, 2, 0, 3)
    long = RetrievedChunk("book", 2, 0.9, "原" * 8001, (), 3, 3, 3, 8004)
    retrieval = HybridSearchResult(
        "book", version, tuple(RankedEvidence(chunk, rank, None, 1.0) for rank, chunk in enumerate((short, long), 1)),
        ("vector",), "disabled", None,
    )
    retrieve = AsyncMock(return_value=retrieval)
    repo = RunRepository(run_database)
    checkpoints = ReadingCheckpoints(InMemorySaver())
    service = ReadingService(run_database, run_database.kw["bind"], checkpoints,
                             storage=None, queue=None, retrieve=retrieve, config_version="v1")
    prior = ()
    if long_history:
        previous_table = EvidenceTable.from_result(retrieval, "book")
        chapter = previous_table.entries[0].model_copy(update={"heading_path": ("旧章节",)})
        questions = ("什么是齐物？", "只引用当前书的原文。", "旧问题待确认。", "近期一？", "近期二？", "近期三？")
        prior = tuple(CompletedTurn(
            turn_id=uuid4(), question=question, answer="旧回答" * 400 if index < 3 else "近期回答",
            citation_check=CitationCheck(citations=(chapter,) if index == len(questions) - 1 else (), unknown_numbers=()),
            evidence_count=int(index == len(questions) - 1),
        ) for index, question in enumerate(questions))
        for session_id in sessions:
            await checkpoints.save(session_id, prior)

    if persistent_memory:
        from ai_read_harness.context.compressor.strategies.extractive import (
            extract_summary,
        )

        cache = AsyncMock(return_value=extract_summary(tuple((str(turn.turn_id), turn.question) for turn in prior[:3])))
        bind = Mock(return_value=SimpleNamespace(read_summary=cache))
        monkeypatch.setattr(service, "bind_memory", bind)

    async def authorize(user_id, session_id):
        if user_id != "reader" or session_id not in sessions:
            raise ReadingSessionNotFound()
        return ReadingSession(id=session_id, user_id=user_id, book_id="book")

    visible, hidden = (("C2", "C3") if token_selection else ("C1", "C2"))
    expected_evidence = [{"id": "C1", "text": short.text}]
    if token_selection:
        expected_evidence.append({"id": "C2", "text": long.text})

    async def complete(system, user, *, stage, **options):
        data = json.loads(user)
        if long_history and stage != "rewrite":
            assert data["previous_citation_chapter"] == ["旧章节"]
        else:
            assert "previous_citation_chapter" not in data
        if long_history:
            assert data["history_summary"]["covered_turn_count"] == 3
            assert data["history_summary"]["covered_through_turn_id"] == str(prior[2].turn_id)
            assert [turn["question"] for turn in data["history"]] == [turn.question for turn in prior[-3:]]
        if stage == "rewrite":
            return "齐物 原文"
        assert data["evidence"] == expected_evidence
        return json.dumps({"status": "answered", "paragraphs": [
            {"text": "解释", "citation_ids": [hidden if stage == "generate" else visible]},
        ]})

    def count(system, user, **options):
        data = json.loads(user)
        cost = 30 + 40 * len(data.get("evidence", ()))
        cost += sum(len(turn["answer"]) for turn in data["history"]) + (15 if "history_summary" in data else 0)
        cost += 5 if "previous_citation_chapter" in data else 0
        return InputTokenCount(tokens=cost, precision="exact")

    monkeypatch.setattr(service, "get_session", authorize)
    monkeypatch.setattr(service, "_version", AsyncMock(return_value=version))
    monkeypatch.setattr(service, "load_skill_config", AsyncMock(return_value=None))
    monkeypatch.setattr(api.settings.retrieval, "qa_enabled", True)
    monkeypatch.setattr(api.settings.run_dispatch, "worker_mode", "embedded")
    monkeypatch.setattr(api.settings.llm, "reading_context_token_selection_enabled", token_selection)
    monkeypatch.setattr(api.settings.llm, "reading_memory_enabled", persistent_memory)
    model = SimpleNamespace(complete=AsyncMock(side_effect=complete), count_input_tokens=count,
                            context_window_tokens=lambda: 2048 + 150)
    runtime = SimpleNamespace(chat=model, runs=repo, reading=service, runner=RunRunner(), config_version="v1")
    app = FastAPI()
    install_api(app)
    app.include_router(reading_router)
    app.include_router(router)
    app.state.reading_service = service
    app.state.reading_chat = model
    app.state.run_repository = repo
    app.state.run_config_version = "v1"

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        path = f"/api/v1/reading-sessions/{sessions[0]}/turns"
        body = {"turn_id": str(uuid4()), "question": "原文在哪？"}
        denied = await client.post(path, headers={"X-User-Id": "other"}, json=body)
        assert denied.status_code == 404 and retrieve.await_count == 0
        sync = await client.post(path, headers={"X-User-Id": "reader"}, json=body)
        assert sync.status_code == 200
        replay = await client.post(path, headers={"X-User-Id": "reader"}, json=body)
        assert replay.json()["data"] == sync.json()["data"]
        queued_body = {**body, "turn_id": str(uuid4()), "session_id": str(sessions[1])}
        queued = await client.post(
            "/api/v1/runs", headers={"X-User-Id": "reader", "Idempotency-Key": "reading-context"},
            json=queued_body,
        )
        assert queued.status_code == 202
        assert await build_reading_worker(runtime).run_one()
        run = await repo.get("reader", UUID(queued.json()["data"]["run_id"]))
        replay = await client.post(
            "/api/v1/runs", headers={"X-User-Id": "reader", "Idempotency-Key": "reading-context-replay"},
            json=queued_body,
        )
        assert replay.status_code == 202
        assert await build_reading_worker(runtime).run_one()
        replayed_run = await repo.get("reader", UUID(replay.json()["data"]["run_id"]))

    assert run.status == "completed"
    assert run.result["answer"] == sync.json()["data"]["answer"] == f"解释 [{visible}]"
    assert run.result["answer_format"] == sync.json()["data"]["answer_format"] == "markdown"
    assert run.result["citations"] == sync.json()["data"]["citations"]
    assert replayed_run.status == "completed" and replayed_run.result == run.result
    expected_stages = ["rewrite", "generate", "correct"] if long_history else ["generate", "correct"]
    assert [call.kwargs["stage"] for call in model.complete.await_args_list] == expected_stages * 2
    for session_id in sessions:
        turns = await checkpoints.read(session_id)
        assert turns[:-1] == prior
        assert [citation.citation_id for citation in turns[-1].citation_check.citations] == [visible]
    assert retrieve.await_count == 2
    if persistent_memory:
        # Binding is inert until the authorized turn needs a summary.
        assert [call.args for call in bind.call_args_list] == [
            ("other", sessions[0]), ("reader", sessions[0]), ("reader", sessions[0]),
            ("reader", sessions[1]), ("reader", sessions[1]),
        ]
        assert cache.await_count == 2


@pytest.fixture
def exported_reading_runs(monkeypatch):
    import langfuse
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )

    from app.core.settings import LangfuseSettings

    sdk_client = langfuse.Langfuse
    exporters = []

    def new_client(**params):
        # API and external Worker run in separate processes in production.
        exporter = InMemorySpanExporter()
        exporters.append(exporter)
        params["public_key"] = f"pk-lf-test-{uuid4()}"
        return sdk_client(span_exporter=exporter, **params)

    monkeypatch.setattr(langfuse, "Langfuse", new_client)
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    monkeypatch.setattr(reading_bootstrap.settings, "langfuse", LangfuseSettings(_env_file=None))
    return lambda: [span for exporter in exporters for span in exporter.get_finished_spans()]


async def test_api_lifespan_dispatches_reading_runs(reading_runtime, monkeypatch, exported_reading_runs):
    reading, turn = reading_runtime
    monkeypatch.setattr(api.settings.run_dispatch, "worker_mode", "embedded")
    app = FastAPI(lifespan=api.lifespan)
    install_api(app)
    app.include_router(router)
    session_id = str(uuid4())
    headers = {"X-User-Id": "reader", "Idempotency-Key": "lifespan"}
    async with api.lifespan(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            created = await client.post(
                "/api/v1/runs", headers=headers,
                json={"session_id": session_id, "turn_id": str(turn.completed.turn_id), "question": "question"},
            )
            assert created.status_code == 202
            path = f"/api/v1/runs/{created.json()['data']['run_id']}"
            async with asyncio.timeout(5):
                while True:
                    run = (await client.get(path, headers=headers)).json()["data"]
                    if run["status"] not in ("queued", "running"):
                        break
                    await asyncio.sleep(.03)
            assert run["status"] == "completed"
            assert run["result"]["answer"] == "answer"
            reading.run_turn.assert_awaited_once()
            assert reading.run_turn.await_args.kwargs["managed_run"] is True
    assert not hasattr(app.state, "run_repository")
    trace, = exported_reading_runs()
    assert trace.name == "reading.run"
    assert json.loads(trace.attributes["langfuse.observation.metadata.run_id"]) == run["run_id"]


async def test_external_worker_finishes_after_api_shutdown(run_database, reading_runtime, monkeypatch,
                                                           exported_reading_runs):
    reading, turn = reading_runtime
    monkeypatch.setattr(api.settings.run_dispatch, "worker_mode", "external")
    started, release, stop = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def finish_turn(*args, **kwargs):
        started.set()
        await release.wait()
        return turn

    reading.run_turn.side_effect = finish_turn
    embedded_worker = AsyncMock()
    monkeypatch.setattr(api, "build_reading_worker", embedded_worker)
    app = FastAPI(lifespan=api.lifespan)
    install_api(app)
    app.include_router(router)
    repo = RunRepository(run_database)
    headers = {"X-User-Id": "reader", "Idempotency-Key": "external"}
    worker_task = None

    try:
        async with api.lifespan(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                created = await client.post(
                    "/api/v1/runs", headers=headers,
                    json={"session_id": str(uuid4()), "turn_id": str(turn.completed.turn_id), "question": "question"},
                )
            assert created.status_code == 202
            run_id = UUID(created.json()["data"]["run_id"])
            assert (await repo.get("reader", run_id)).status == "queued"
            embedded_worker.assert_not_called()
            worker_task = asyncio.create_task(run_worker(stop))
            await asyncio.wait_for(started.wait(), timeout=5)
            assert (await repo.get("reader", run_id)).status == "running"
        assert not hasattr(app.state, "run_repository")
        stop.set()
        release.set()
        await asyncio.wait_for(worker_task, timeout=5)
        run = await repo.get("reader", run_id)
        assert (run.status, run.attempt, run.result["answer"]) == ("completed", 1, "answer")
        reading.run_turn.assert_awaited_once()
        trace, = exported_reading_runs()
        assert trace.name == "reading.run"
        assert json.loads(trace.attributes["langfuse.observation.metadata.run_id"]) == str(run_id)
    finally:
        stop.set()
        release.set()
        if worker_task is not None and not worker_task.done():
            await asyncio.wait_for(worker_task, timeout=5)


async def test_standalone_worker_recovers_after_shutdown_grace_expires(run_database, reading_runtime, monkeypatch):
    reading, turn = reading_runtime
    monkeypatch.setattr(api.settings.run_dispatch, "worker_mode", "external")
    monkeypatch.setattr(api.settings.run_dispatch, "shutdown_grace_seconds", 0.05)
    first_started, first_stop, second_stop = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def read(*args, **kwargs):
        if not first_started.is_set():
            first_started.set()
            await asyncio.Future()
        second_stop.set()
        return turn

    reading.run_turn.side_effect = read
    repo = RunRepository(run_database)
    _, config_version = reading_bootstrap.build_reading_runner(api.settings)
    run, _ = await repo.create("reader", "forced-shutdown", "reading:session", "reading", {
        "session_id": str(uuid4()), "turn_id": str(turn.completed.turn_id), "question": "question",
    }, config_version)

    first_worker = asyncio.create_task(run_worker(first_stop))
    try:
        await asyncio.wait_for(first_started.wait(), timeout=5)
    finally:
        first_stop.set()
        await asyncio.wait_for(first_worker, timeout=5)
    assert (await repo.get("reader", run.id)).status == "running"
    await expire_lease(run_database, run.id, seconds_ago=10)
    monkeypatch.setattr(api.settings.run_dispatch, "shutdown_grace_seconds", 2)
    await asyncio.wait_for(run_worker(second_stop), timeout=5)

    finished = await repo.get("reader", run.id)
    assert (finished.status, finished.attempt, finished.result["answer"]) == ("completed", 2, "answer")
    events = await repo.events("reader", run.id, after=0, limit=10)
    assert [event.type for event in events] == ["queued", "running", "checkpoint_saved", "resumed", "completed"]
