import asyncio
import json

import pytest
from ai_read_harness.agent.config import restore_config
from ai_read_harness.agent.recovery import AgentRecoverySnapshot
from ai_read_harness.checkpoints import (
    CheckpointConflict,
    InvalidCheckpoint,
    RecoveryIncompatible,
    WorkflowIdentity,
)
from ai_read_harness.contracts import Contract
from ai_read_harness.run.exceptions import (
    RunAlreadyExists,
    RunCancellationRequested,
    RunNotFound,
    RunOwnershipLost,
    RunRepositoryUnavailable,
)
from ai_read_harness.run.models import RunOptions
from ai_read_harness.run.service import RunService
from ai_read_harness.runtime import Runtime
from ai_read_harness.workflows import PydanticInputCodec
from ai_read_harness.workflows.inputs import EncodedWorkflowInput


class Item(Contract):
    names: tuple[str, ...]


class Echo:
    identity = WorkflowIdentity(name="echo", version="1")
    input_codec = PydanticInputCodec(Item, version="1")

    async def run(self, input, *, context):
        return input


async def create(repo):
    return await repo.create_with_input(
        run_id="r",
        workflow=Echo.identity,
        effective_timeout_seconds=60,
        encoded=EncodedWorkflowInput(codec_version="1", payload={"names": ["初始"]}),
    )


def test_service_roundtrip_before_admission(backend):
    async def check(repo, manager):
        service = RunService(runtime=Runtime(repository=repo))
        original = Item(names=("初始",))
        result = await service.run(workflow=Echo(), input=original)
        assert result.output == original and result.output is not original

        class Broken(Echo):
            @property
            def input_codec(self):
                raise AttributeError("broken")

        with pytest.raises(AttributeError):
            await service.run(
                workflow=Broken(), input=original, options=RunOptions(run_id="bad")
            )
        with pytest.raises(RunNotFound):
            await repo.get("bad")

    backend(check)


def test_input_snapshot_immutable_and_versioned(backend):
    async def check(repo, manager):
        run = await create(repo)
        with pytest.raises(RunAlreadyExists):
            await create(repo)
        owner = (await repo.acquire(run_id="r")).ownership
        saved = await manager.load_workflow_input(owner)
        assert saved.restore(
            run=run, workflow=Echo.identity, codec=Echo.input_codec
        ) == Item(names=("初始",))
        with pytest.raises(RecoveryIncompatible):
            saved.restore(
                run=run,
                workflow=Echo.identity,
                codec=PydanticInputCodec(Item, version="2"),
            )
        with pytest.raises(RecoveryIncompatible):
            saved.restore(
                run=run,
                workflow=WorkflowIdentity(name="echo", version="2"),
                codec=Echo.input_codec,
            )
        with pytest.raises(InvalidCheckpoint):
            saved.restore(
                run=run.model_copy(update={"run_id": "wrong"}),
                workflow=Echo.identity,
                codec=Echo.input_codec,
            )
        saved.payload.clear()
        with pytest.raises(InvalidCheckpoint):
            saved.restore(run=run, workflow=Echo.identity, codec=Echo.input_codec)
        await repo.release(owner)
        successor = (await repo.acquire(run_id="r")).ownership
        with pytest.raises(RunOwnershipLost):
            await repo.load_workflow_input(owner)
        assert (await repo.load_workflow_input(successor)).payload == {
            "names": ["初始"]
        }

    backend(check)


def test_agent_single_assignment_and_transfer(backend, agent):
    async def check(repo, manager):
        await create(repo)
        first = (await repo.acquire(run_id="r")).ownership
        a = repo.bind_agent_recovery(first)
        b = manager.bind_agent_recovery(first)
        assert await a.load() is None
        x, y = await asyncio.gather(a.commit(**agent()), b.commit(**agent()))
        assert x == y
        assert restore_config(x.config_snapshot) == agent()["config"]
        assert len(x.identity_digests) == 7
        with pytest.raises(RecoveryIncompatible, match="input"):
            x.require_compatible(agent("changed")["identity"])
        with pytest.raises(CheckpointConflict):
            await a.commit(**agent("changed"))
        x.recovery_identity.input.resource_scope.clear()
        with pytest.raises(InvalidCheckpoint):
            x.require_compatible(agent()["identity"])
        assert await a.load() == y
        await repo.release(first)
        successor = (await repo.acquire(run_id="r")).ownership
        with pytest.raises(RunOwnershipLost):
            await a.commit(**agent())
        handle = repo.bind_agent_recovery(successor)
        assert await handle.commit(**agent()) == y
        await repo.request_cancel("r")
        with pytest.raises(RunCancellationRequested):
            await handle.commit(**agent())

    backend(check)


def test_agent_corrupt_or_inconsistent(backend, agent):
    async def check(repo, manager):
        await create(repo)
        owner = (await repo.acquire(run_id="r")).ownership
        handle = repo.bind_agent_recovery(owner)
        bad = agent()
        bad["identity"].config["name"] = "other"
        with pytest.raises(ValueError):
            await handle.commit(**bad)
        assert await handle.load() is None
        original = await handle.commit(**agent())
        with pytest.raises(InvalidCheckpoint):
            AgentRecoverySnapshot.read(original.model_dump_json(), run_id="wrong")
        for key in ["identity_digests", "config_snapshot", "recovery_identity"]:
            data = original.model_dump(mode="json")
            data[key].clear()
            with pytest.raises(InvalidCheckpoint):
                AgentRecoverySnapshot.read(json.dumps(data), run_id="r")

    backend(check)


def test_conflicting_first_commits_have_one_winner(backend, agent):
    async def check(repo, manager):
        await create(repo)
        owner = (await repo.acquire(run_id="r")).ownership
        first = repo.bind_agent_recovery(owner)
        second = manager.bind_agent_recovery(owner)
        outcomes = await asyncio.gather(
            first.commit(**agent("first")),
            second.commit(**agent("second")),
            return_exceptions=True,
        )
        assert sum(isinstance(x, CheckpointConflict) for x in outcomes) == 1
        assert await first.load() == await second.load()
        assert await first.load() in outcomes

    backend(check)


def test_codec_must_round_trip_before_creation(backend):
    class Lossy:
        version = "v1"

        def encode(self, value):
            return {"value": value}

        def decode(self, payload):
            return 0

    class BadEcho(Echo):
        input_codec = Lossy()

    async def check(repo, manager):
        service = RunService(runtime=Runtime(repository=repo))
        with pytest.raises(InvalidCheckpoint):
            await service.run(
                workflow=BadEcho(), input=False, options=RunOptions(run_id="r")
            )
        with pytest.raises(RunNotFound):
            await repo.get("r")

    backend(check)


def test_atomic_input_rollback_and_pool_restart(database, agent):
    from ai_read_harness.storage.postgres import PostgresRunRepository, PostgresStore
    from psycopg import sql

    async def check(store, dsn):
        await store.migrate()
        repo = PostgresRunRepository(store)
        table = sql.Identifier(store.schema, "workflow_inputs")
        async with store.transaction() as cur:
            await cur.execute(
                sql.SQL(
                    "ALTER TABLE {} ADD CONSTRAINT reject_input CHECK (false)"
                ).format(table)
            )
        with pytest.raises(RunRepositoryUnavailable):
            await create(repo)
        with pytest.raises(RunNotFound):
            await repo.get("r")
        async with store.transaction() as cur:
            await cur.execute(
                sql.SQL("ALTER TABLE {} DROP CONSTRAINT reject_input").format(table)
            )
        async with PostgresStore.connect(dsn, schema=store.schema) as first:
            run = await create(PostgresRunRepository(first))
        owner = (await repo.acquire(run_id="r")).ownership
        assert (await repo.load_workflow_input(owner)).created_at == run.created_at
        await repo.bind_agent_recovery(owner).commit(**agent())
        async with store.transaction() as cur:
            await cur.execute(
                sql.SQL(
                    "UPDATE {} SET snapshot=json_build_object('run_id',run_id)"
                ).format(sql.Identifier(store.schema, "agent_recovery_snapshots"))
            )
        with pytest.raises(InvalidCheckpoint):
            await repo.bind_agent_recovery(owner).commit(**agent())

    database(check)
