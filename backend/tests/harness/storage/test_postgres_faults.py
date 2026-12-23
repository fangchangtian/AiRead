"""Phase 4 fault injection against disposable PostgreSQL only."""

import asyncio
import multiprocessing
import os
from contextlib import asynccontextmanager

import pytest

pytest.importorskip("psycopg")
pytest.importorskip("psycopg_pool")

from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg_pool import AsyncConnectionPool

from ai_read_harness.assembly import postgres_runtime
from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.run.attempt import RunAttemptOutcome
from ai_read_harness.run.exceptions import RunOwnershipLost, RunRepositoryUnavailable
from ai_read_harness.run.lifecycle import RunStatus
from ai_read_harness.run.models import RunOptions
from ai_read_harness.run.operations import WorkflowSucceeded
from ai_read_harness.run.service import RunService
from ai_read_harness.storage.postgres import PostgresStore, PostgresRunRepository
from ai_read_harness.workflows import PydanticInputCodec
from ai_read_harness.workflows.inputs import EncodedWorkflowInput

IDENTITY = WorkflowIdentity(name="race", version="1")


class Contender:
    identity = IDENTITY
    input_codec = PydanticInputCodec(WorkflowIdentity, version="1")

    def __init__(self, directory, rejected, proceed):
        self.directory = directory
        self.rejected = rejected
        self.proceed = proceed

    async def run(self, input, *, context):
        raise AssertionError("Unexpected restart")

    async def resume(self, input, *, context):
        assert input == IDENTITY and context.run_context.attempt == 2
        with (self.directory / "entered").open("x") as f:
            f.write(str(os.getpid()))
        assert await asyncio.to_thread(self.rejected.wait, 15)
        assert await asyncio.to_thread(self.proceed.wait, 15)
        return "finished"


def compete(schema, directory, barrier, rejected, proceed):
    async def run():
        async with PostgresStore.connect(
            os.environ["TEST_HARNESS_POSTGRES_URL"], schema=schema
        ) as store:
            service = RunService(runtime=await postgres_runtime(store=store))
            workflow = Contender(directory, rejected, proceed)
            await asyncio.to_thread(barrier.wait, 15)
            try:
                result = await service.resume(run_id="r", workflow=workflow)
            except RunOwnershipLost as exc:
                assert "already_owned" in str(exc)
                with (directory / "rejected").open("x") as f:
                    f.write(str(os.getpid()))
                rejected.set()
            else:
                assert result.output == "finished"

    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(run())


def test_two_processes_compete_for_expired_attempt(database, tmp_path):
    async def check(store, dsn):
        await store.migrate()
        repo = PostgresRunRepository(store)
        await repo.create_with_input(
            run_id="r",
            workflow=IDENTITY,
            effective_timeout_seconds=90,
            encoded=EncodedWorkflowInput(
                codec_version="1", payload=IDENTITY.model_dump()
            ),
        )
        old = await repo.acquire(run_id="r", lease_seconds=0.1)
        await asyncio.sleep(0.15)
        ctx = multiprocessing.get_context("spawn")
        rejected, proceed = ctx.Event(), ctx.Event()
        args = (store.schema, tmp_path, ctx.Barrier(2), rejected, proceed)
        children = []
        try:
            for _ in range(2):
                child = ctx.Process(target=compete, args=args)
                child.start()
                children.append(child)
            assert await asyncio.to_thread(rejected.wait, 25)
            with pytest.raises(RunOwnershipLost):
                await repo.finalize(old.ownership, outcome=WorkflowSucceeded())
            first, active = await repo.list_attempts("r")
            assert first.outcome is RunAttemptOutcome.OWNERSHIP_LOST
            assert active.outcome is None
            proceed.set()
            for child in children:
                await asyncio.to_thread(child.join, 20)
                assert child.exitcode == 0
            assert {
                int((tmp_path / name).read_text()) for name in ("entered", "rejected")
            } == {p.pid for p in children}
        finally:
            proceed.set()
            for child in children:
                if child.is_alive():
                    child.kill()
                child.join()
                child.close()
        saved = await repo.get("r")
        assert saved.status is RunStatus.COMPLETED and saved.last_attempt == 2
        assert saved.deadline_at == old.run.deadline_at
        assert (await repo.list_attempts("r"))[-1].outcome is RunAttemptOutcome.FINISHED

    database(check)


class Disconnect:
    """Forward one local test pool. Drop exactly one transfer at a transaction boundary."""

    def __init__(self, port):
        self.port = port
        self.armed = None
        self.dropped = None
        self.connections = set()

    async def pipe(self, reader, writer, direction):
        while data := await reader.read(65536):
            if self.armed == direction:
                self.dropped, self.armed = direction, None
                return
            writer.write(data)
            await writer.drain()

    async def accept(self, client, downstream):
        task = asyncio.current_task()
        self.connections.add(task)
        try:
            server, upstream = await asyncio.open_connection("127.0.0.1", self.port)
            pumps = [
                asyncio.create_task(self.pipe(client, upstream, "request")),
                asyncio.create_task(self.pipe(server, downstream, "reply")),
            ]
            try:
                await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for pump in pumps:
                    pump.cancel()
                await asyncio.gather(*pumps, return_exceptions=True)
                upstream.close()
                await upstream.wait_closed()
        finally:
            downstream.close()
            await downstream.wait_closed()
            self.connections.discard(task)


@asynccontextmanager
async def local_fault_store(store, dsn):
    settings = conninfo_to_dict(dsn)
    if settings.get("host") not in ("127.0.0.1", "localhost") or settings.get(
        "hostaddr"
    ):
        pytest.skip("Socket fault injection requires a loopback PostgreSQL test DSN")
    relay = Disconnect(int(settings.get("port", 5432)))
    server = await asyncio.start_server(relay.accept, "127.0.0.1", 0)
    try:
        async with server:
            port = server.sockets[0].getsockname()[1]
            local = make_conninfo(dsn, port=port, hostaddr="127.0.0.1")
            async with AsyncConnectionPool(
                local, min_size=1, max_size=1, open=False
            ) as pool:
                yield PostgresStore.from_pool(pool, schema=store.schema), relay
    finally:
        if relay.connections:
            await asyncio.wait_for(asyncio.gather(*relay.connections), 5)


@pytest.mark.parametrize("direction", ["request", "reply"])
@pytest.mark.parametrize("operation", ["acquire", "finalize"])
def test_disconnect_at_commit(database, monkeypatch, direction, operation):
    async def check(store, dsn):
        await store.migrate()
        authority = PostgresRunRepository(store)
        calls = []
        writes = []
        async with local_fault_store(store, dsn) as (faulty, relay):
            runtime = await postgres_runtime(store=faulty)
            transaction = faulty.transaction

            @asynccontextmanager
            async def interrupt():
                async with transaction() as cur:
                    yield cur
                    # Single connection, no other SQL between this point and COMMIT.
                    target = "INSERT 0 1" if operation == "acquire" else "UPDATE 1"
                    if cur.statusmessage == target:
                        writes.append(target)
                        if relay.dropped is None:
                            relay.armed = direction

            class Flow:
                identity = IDENTITY

                async def run(self, input, *, context):
                    calls.append(context.run_context.attempt)
                    return input

            class Recoverable(Flow):
                input_codec = PydanticInputCodec(WorkflowIdentity, version="1")

                async def resume(self, input, *, context):
                    raise AssertionError("Unexpected successor")

            service = RunService(runtime=runtime)
            if operation == "acquire":
                await authority.create_with_input(
                    run_id="r",
                    workflow=IDENTITY,
                    effective_timeout_seconds=60,
                    encoded=EncodedWorkflowInput(
                        codec_version="1", payload=IDENTITY.model_dump()
                    ),
                )
            monkeypatch.setattr(faulty, "transaction", interrupt)
            if operation == "acquire":
                with pytest.raises(RunRepositoryUnavailable):
                    await service.resume(run_id="r", workflow=Recoverable())
                assert not calls
            else:
                result = await service.run(
                    workflow=Flow(), input=42, options=RunOptions(run_id="r")
                )
                assert result.output == 42 and calls == [1]
            assert relay.dropped == direction
            saved = await authority.get("r")
            assert await runtime.repository.get("r") == saved
            history = await authority.list_attempts("r")
            if operation == "acquire":
                assert len(writes) == 1
                if direction == "request":
                    assert saved.status is RunStatus.QUEUED and not history
                else:
                    assert saved.status is RunStatus.RUNNING and len(history) == 1
                    assert history[0].outcome is None
                    assert (
                        await authority.acquire(run_id="r")
                    ).reason.value == "already_owned"
            else:
                assert saved.status is RunStatus.COMPLETED
                assert (
                    len(history) == 1
                    and history[0].outcome is RunAttemptOutcome.FINISHED
                )
                assert len(writes) == (2 if direction == "request" else 1)

    database(check)
