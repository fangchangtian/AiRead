import asyncio

import pytest
from ai_read_harness.checkpoints import RecoveryIncompatible, WorkflowIdentity
from ai_read_harness.contracts import Contract
from ai_read_harness.exceptions import ConfigurationError
from ai_read_harness.run.exceptions import (
    RunAlreadyExists,
    RunOwnershipLost,
    RunResultUnavailable,
)
from ai_read_harness.run.lifecycle import RunStatus
from ai_read_harness.run.models import RunDispatchMode, RunOptions
from ai_read_harness.run.operations import WorkflowSucceeded
from ai_read_harness.run.service import RunService
from ai_read_harness.runtime import Runtime
from ai_read_harness.scheduler import (
    InProcessScheduler,
    SchedulerConfig,
    WorkflowRegistry,
)
from ai_read_harness.workflows import (
    PydanticInputCodec,
    PydanticOutputCodec,
    WorkflowOutputSnapshot,
)


class Data(Contract):
    text: str


class Echo:
    identity = WorkflowIdentity(name="echo", version="1")
    input_codec = PydanticInputCodec(Data, version="1")
    output_codec = PydanticOutputCodec(Data, version="1")

    async def run(self, input, *, context):
        return input

    async def resume(self, input, *, context):
        return Data(text="resumed " + input.text)


def service_for(repo, factory=Echo):
    registry = WorkflowRegistry()
    registry.register(identity=Echo.identity, factory=factory)
    return RunService(runtime=Runtime(repository=repo), registry=registry)


def scheduler(service, capacity=1, grace=1.0):
    return InProcessScheduler(
        service=service,
        config=SchedulerConfig(
            max_concurrency=capacity,
            poll_interval_seconds=0.01,
            shutdown_grace_seconds=grace,
        ),
    )


async def wait_for(service, key, status=RunStatus.COMPLETED):
    async with asyncio.timeout(6):
        while (await service.get(key)).status is not status:
            await asyncio.sleep(0.01)


async def submit(service, key):
    return await service.submit(
        workflow=Echo(), input=Data(text=key), options=RunOptions(run_id=key)
    )


def test_submission_and_direct_isolation(backend):
    async def check(repo, manager):
        service = service_for(repo)
        with pytest.raises(ConfigurationError):
            await submit(RunService(runtime=Runtime(repository=repo)), "bad")
        await repo.create(
            run_id="direct", workflow=Echo.identity, effective_timeout_seconds=None
        )
        queued = await submit(service, "a")
        assert queued.dispatch_mode is RunDispatchMode.SCHEDULED
        assert queued.started_at is None and queued.last_attempt == 0
        with pytest.raises(RunAlreadyExists):
            await submit(service, "a")
        with pytest.raises(RunResultUnavailable):
            await service.get_result("a")
        assert await service.scheduled_ids(after=None, limit=10) == ("a",)
        await service.dispatch_scheduled("direct")
        assert not await repo.list_attempts("direct")
        await service.cancel("a")
        assert (await service.get_result("a")).status is RunStatus.CANCELLED
        assert not await repo.list_attempts("a")
        direct = await service.run(workflow=Echo(), input=Data(text="hello"))
        assert (await service.get_result(direct.run_id)).output == direct.output
        changed = Echo()
        changed.output_codec = PydanticOutputCodec(Data, version="2")
        with pytest.raises(RecoveryIncompatible):
            await service.get_result(direct.run_id, workflow=changed)

    backend(check)


def test_bounded_dispatch_and_concurrent_stop(backend):
    async def check(repo, manager):
        gate = asyncio.Event()
        active = []

        class Blocking(Echo):
            async def run(self, input, *, context):
                active.append(input.text)
                await gate.wait()
                return input

        service = service_for(repo, Blocking)
        for key in "abc":
            await submit(service, key)
        worker = scheduler(service, 2)
        await worker.start()
        try:
            async with asyncio.timeout(5):
                while len(active) < 2:
                    await asyncio.sleep(0.01)
            assert sorted(active) == ["a", "b"]
            assert (await service.get("c")).started_at is None
            gate.set()
            await wait_for(service, "c")
        finally:
            gate.set()
            await asyncio.gather(worker.stop(), worker.stop())
        assert sorted(active) == ["a", "b", "c"]
        for key in "abc":
            assert (await service_for(repo).get_result(key)).output.text == key

    backend(check)


def test_interrupt_does_not_cancel_and_competing_workers_resume_once(backend):
    async def check(repo, manager):
        started = asyncio.Event()

        class Hanging(Echo):
            async def run(self, input, *, context):
                started.set()
                await asyncio.Event().wait()

        service = service_for(repo, Hanging)
        await submit(service, "restart")
        first = scheduler(service, grace=0.0)
        await first.start()
        try:
            await asyncio.wait_for(started.wait(), 5)
        finally:
            await first.stop()
        old = await service.get("restart")
        assert old.status is RunStatus.RUNNING and old.cancel_requested_at is None
        workers = [scheduler(service_for(repo)) for _ in range(2)]
        for worker in workers:
            await worker.start()
        try:
            await wait_for(service, "restart")
        finally:
            await asyncio.gather(*(worker.stop() for worker in workers))
        final = await service.get("restart")
        assert final.last_attempt == 2 and old.deadline_at == final.deadline_at
        assert (await service.get_result("restart")).output.text == "resumed restart"

    backend(check)


def test_failure_isolation_and_cancel(backend):
    async def check(repo, manager):
        class Broken(Echo):
            async def run(self, input, *, context):
                if input.text == "a":
                    raise ValueError("private")
                if input.text == "b":
                    return "wrong type"
                if input.text == "c":
                    await asyncio.Event().wait()
                return input

        service = service_for(repo, Broken)
        for key in "abcd":
            await submit(service, key)
        worker = scheduler(service)
        await worker.start()
        try:
            await wait_for(service, "c", RunStatus.RUNNING)
            await service.cancel("c")
            await wait_for(service, "d")
            for key in "ab":
                assert (await service.get_result(key)).status is RunStatus.FAILED
            assert (await service.get_result("c")).status is RunStatus.CANCELLED
            for key in "abc":
                assert await repo.load_output(key) is None
        finally:
            await worker.stop()

    backend(check)


def test_output_fenced_with_success(backend):
    async def check(repo, manager):
        service = service_for(repo)
        await submit(service, "a")
        old = await repo.acquire(run_id="a")
        snapshot = WorkflowOutputSnapshot.encode(
            old.run, Echo.output_codec, Data(text="stale")
        )
        await repo.release(old.ownership)
        new = await repo.acquire(run_id="a")
        with pytest.raises(RunOwnershipLost):
            await repo.finalize(
                old.ownership, outcome=WorkflowSucceeded(output_snapshot=snapshot)
            )
        from ai_read_harness.checkpoints import InvalidCheckpoint

        with pytest.raises(InvalidCheckpoint):
            await repo.finalize(
                new.ownership, outcome=WorkflowSucceeded(output_snapshot=snapshot)
            )
        assert await repo.load_output("a") is None
        await service.cancel("a")
        result = await repo.finalize(
            new.ownership, outcome=WorkflowSucceeded(output_snapshot=snapshot)
        )
        assert (
            result.status is RunStatus.CANCELLED and await repo.load_output("a") is None
        )

    backend(check)


def test_pool_restart_and_expired_lease(database):
    async def check(store, dsn):
        from ai_read_harness.storage.postgres import (
            PostgresRunRepository,
            PostgresStore,
        )

        await store.migrate()
        async with PostgresStore.connect(dsn, schema=store.schema) as first:
            repo = PostgresRunRepository(first)
            service = service_for(repo)
            await submit(service, "orphan")
            await repo.acquire(run_id="orphan", lease_seconds=0.05)
            await submit(service, "queued")
        await asyncio.sleep(0.06)
        async with PostgresStore.connect(dsn, schema=store.schema) as second:
            service = service_for(PostgresRunRepository(second))
            worker = scheduler(service)
            await worker.start()
            try:
                await wait_for(service, "orphan")
                await wait_for(service, "queued")
            finally:
                await worker.stop()
        third = service_for(PostgresRunRepository(store))
        assert (await third.get_result("orphan")).output.text == "resumed orphan"
        assert (await third.get_result("queued")).output.text == "queued"

    database(check)


def test_incompatible_version_does_not_claim_or_block_next(backend):
    async def check(repo, manager):
        original = service_for(repo)
        await submit(original, "a")
        await submit(original, "b")

        class Changed(Echo):
            input_codec = PydanticInputCodec(Data, version="2")

        changed = service_for(repo, Changed)
        with pytest.raises(RecoveryIncompatible):
            await changed.dispatch_scheduled("a")
        assert not await repo.list_attempts("a")
        calls = 0

        def intermittent():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ConfigurationError("unavailable")
            return Echo()

        worker = scheduler(service_for(repo, intermittent))
        await worker.start()
        try:
            await wait_for(original, "b")
            await wait_for(original, "a")
        finally:
            await worker.stop()

    backend(check)


def test_orphan_timeout_closes_without_second_attempt(backend):
    async def check(repo, manager):
        service = service_for(repo)
        await service.submit(
            workflow=Echo(),
            input=Data(text="x"),
            options=RunOptions(run_id="x", timeout_seconds=0.01),
        )
        await repo.acquire(run_id="x", lease_seconds=0.02)
        await asyncio.sleep(0.04)
        await service.dispatch_scheduled("x")
        assert (await service.get_result("x")).status is RunStatus.TIMED_OUT
        assert len(await repo.list_attempts("x")) == 1
        assert await repo.load_output("x") is None

    backend(check)


def test_atomic_output_and_corruption(database, monkeypatch):
    async def check(store, dsn):
        from ai_read_harness.checkpoints import InvalidCheckpoint
        from ai_read_harness.storage.postgres import PostgresRunRepository
        from psycopg import sql

        await store.migrate()
        repo = PostgresRunRepository(store)
        service = service_for(repo)
        await submit(service, "x")
        grant = await repo.acquire(run_id="x")
        fact = WorkflowSucceeded(
            output_snapshot=WorkflowOutputSnapshot.encode(
                grant.run, Echo.output_codec, Data(text="confirmed")
            )
        )
        publish = repo._publish

        async def rollback(cur, before, after):
            await publish(cur, before, after)
            raise RuntimeError("before commit")

        with monkeypatch.context() as patch:
            patch.setattr(repo, "_publish", rollback)
            with pytest.raises(RuntimeError, match="before commit"):
                await repo.finalize(grant.ownership, outcome=fact)
        assert (await service.get("x")).status is RunStatus.RUNNING
        assert (await repo.list_attempts("x"))[0].ended_at is None
        assert await repo.load_output("x") is None
        await repo.finalize(grant.ownership, outcome=fact)
        assert (await service.get_result("x")).output.text == "confirmed"
        async with store.transaction() as cur:
            await cur.execute(
                sql.SQL(
                    "UPDATE {} SET output_snapshot=replace(output_snapshot::text,'confirmed','tampered')::json"
                ).format(sql.Identifier(store.schema, "runs"))
            )
        with pytest.raises(InvalidCheckpoint):
            await service.get_result("x")

    database(check)


def test_registry_and_scheduler_validation():
    registry = WorkflowRegistry()
    registry.register(identity=Echo.identity, factory=Echo)
    with pytest.raises(ConfigurationError):
        registry.register(identity=Echo.identity, factory=Echo)
    with pytest.raises(ConfigurationError):
        registry.resolve(WorkflowIdentity(name="echo", version="2"))
    with pytest.raises(ValueError):
        SchedulerConfig(max_concurrency=0)
    with pytest.raises(ConfigurationError):
        asyncio.run(scheduler(RunService.in_memory()).start())


def _crashing_worker(schema):
    import os

    from ai_read_harness.run.policy import RunPolicy
    from ai_read_harness.storage.postgres import PostgresRunRepository, PostgresStore

    class Crash(Echo):
        async def run(self, input, *, context):
            await context.ensure_active()
            os._exit(73)

    async def crash():
        async with PostgresStore.connect(
            os.environ["TEST_HARNESS_POSTGRES_URL"], schema=schema
        ) as store:
            registry = WorkflowRegistry()
            registry.register(identity=Echo.identity, factory=Crash)
            service = RunService(
                runtime=Runtime(repository=PostgresRunRepository(store)),
                registry=registry,
                policy=RunPolicy(lease_seconds=1.0),
            )
            worker = scheduler(service)
            await worker.start()
            await asyncio.wait_for(asyncio.Event().wait(), timeout=10)

    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(crash())


def test_scheduler_recovers_after_process_exit(database):
    import multiprocessing

    async def check(store, dsn):
        from ai_read_harness.run.attempt import RunAttemptOutcome
        from ai_read_harness.storage.postgres import PostgresRunRepository

        await store.migrate()
        repo = PostgresRunRepository(store)
        service = service_for(repo)
        await submit(service, "restart")
        child = multiprocessing.get_context("spawn").Process(
            target=_crashing_worker, args=(store.schema,)
        )
        child.start()
        try:
            await asyncio.to_thread(child.join, 25)
            assert child.exitcode == 73
        finally:
            if child.is_alive():
                child.terminate()
                child.join()
            child.close()
        worker = scheduler(service)
        await worker.start()
        try:
            await wait_for(service, "restart")
        finally:
            await worker.stop()
        first, second = await repo.list_attempts("restart")
        assert first.outcome is RunAttemptOutcome.OWNERSHIP_LOST
        assert second.outcome is RunAttemptOutcome.FINISHED
        assert (
            await service_for(repo).get_result("restart")
        ).output.text == "resumed restart"

    database(check)
