import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest
from ai_read_harness.checkpoints import (
    CheckpointConflict,
    InvalidCheckpoint,
    RecoveryIncompatible,
    RecoveryResourceMissing,
    WorkflowIdentity,
)
from ai_read_harness.context import (
    ContextCandidate,
    ContextPipeline,
    ContextPipelineSpec,
)
from ai_read_harness.context.providers import (
    ContextCollector,
    ProviderResult,
    ProviderSpec,
    VersionedProviderResult,
)
from ai_read_harness.context.recovery import MaterialKey, MaterialSnapshot, digest
from ai_read_harness.context.recovery import MaterialRecoveryMode as Mode
from ai_read_harness.exceptions import ContextError
from ai_read_harness.run.context import RunContext
from ai_read_harness.run.exceptions import RunCancellationRequested, RunOwnershipLost


def bind(repo, owner, agent=False):
    context = RunContext(run_id=owner.run_id, attempt=owner.attempt, deadline=None)
    return repo.bind_material_recovery(owner, context=context, agent=agent)


async def start(repo):
    await repo.create(
        run_id="r",
        workflow=WorkflowIdentity(name="test", version="1"),
        effective_timeout_seconds=60,
    )
    return (await repo.acquire(run_id="r")).ownership


def key(step=None):
    return MaterialKey(
        run_id="r",
        provider_name="doc",
        model_step=step,
        provider_input_fingerprint="same",
    )


def snapshot(value, step=None, version="1"):
    payload = {"value": value}
    return MaterialSnapshot.create(
        key=key(step),
        mode=Mode.SNAPSHOT,
        provider_version=version,
        payload=payload,
        content_digest=digest(payload),
    )


def test_first_commit_and_authority(backend):
    async def check(runs, other):
        owner = await start(runs)
        a, b = bind(runs, owner), bind(other, owner)
        results = await asyncio.gather(
            *(r.commit(snapshot(i)) for i, r in enumerate([a, b] * 4))
        )
        assert all(x == results[0] for x in results)
        results[0].payload.clear()
        assert await a.load(key()) == results[1]
        assert await b.load(key(1)) is None
        assert (await b.commit(snapshot("step", 1))).payload == {"value": "step"}
        with pytest.raises(RecoveryIncompatible):
            await a.load(
                key().model_copy(update={"provider_input_fingerprint": "changed"})
            )
        with pytest.raises(RecoveryIncompatible):
            await a.commit(snapshot("new", version="2"))
        with pytest.raises(InvalidCheckpoint):
            await a.load(key().model_copy(update={"run_id": "different"}))
        with pytest.raises(InvalidCheckpoint):
            await a.commit(results[0])
        await runs.release(owner)
        successor = (await other.acquire(run_id="r")).ownership
        new = bind(other, successor)
        assert await new.load(key()) == results[1]
        with pytest.raises(RunOwnershipLost):
            await a.commit(snapshot(42))
        await runs.request_cancel("r")
        with pytest.raises(RunCancellationRequested):
            await new.load(key())

    backend(check)


def test_agent_foundation_required(backend, agent):
    async def check(repo, other):
        owner = await start(repo)
        materials = bind(repo, owner, True)
        with pytest.raises(RecoveryResourceMissing):
            await materials.commit(snapshot("x"))
        await repo.bind_agent_recovery(owner).commit(**agent())
        assert await materials.commit(snapshot("x")) == snapshot("x")
        with pytest.raises(InvalidCheckpoint):
            repo.bind_material_recovery(
                owner, context=RunContext(run_id="r", attempt=2, deadline=None)
            )

    backend(check)


class Source:
    value = "first"
    seen = 0

    def result(self):
        return ProviderResult(
            candidates=(ContextCandidate("id", "summary", "source", 0, self.value),)
        )

    async def provide(self, call, inputs):
        self.seen += 1
        return self.result()

    async def provide_versioned(self, call, inputs):
        return VersionedProviderResult(
            await self.provide(call, inputs), {"version": 3, "ids": [2, 1]}
        )

    async def restore_versioned(self, call, inputs, reference):
        assert reference == {"version": 3, "ids": [2, 1]}
        if self.value == "missing":
            raise RecoveryResourceMissing()
        return self.result()

    def encode(self, row):
        return {"text": row.candidates[0].payload}

    def decode(self, payload):
        return ProviderResult(
            candidates=(
                ContextCandidate("id", "summary", "source", 0, payload["text"]),
            )
        )


class Access:
    version = "v1"
    allowed = True

    async def authorize(self, call, inputs, key):
        if not self.allowed:
            raise PermissionError()


@pytest.mark.parametrize("mode", list(Mode))
def test_collector_on_takeover(backend, mode):
    async def check(repo, other):
        source = Source()
        access = Access()
        spec = ProviderSpec(
            "doc",
            source,
            mode=mode,
            codec=source,
            fingerprint=lambda *_: "same",
            authorizer=access if mode != Mode.REFRESH else None,
        )
        collector = ContextCollector((spec,))

        async def fetch(handle):
            call = SimpleNamespace(run=handle.context, step=1)
            return (
                (await collector.collect(call, material_recovery=handle))
                .candidates[0]
                .payload
            )

        owner = await start(repo)
        first = bind(repo, owner)
        assert await fetch(first) == "first"
        saved = await first.load(key(1))
        await repo.release(owner)
        new = bind(other, (await other.acquire(run_id="r")).ownership)
        if mode == Mode.VERSIONED:
            assert saved.payload == {"version": 3, "ids": [2, 1]}
            assert await fetch(new) == "first"
            assert source.seen == 1
            source.value = "drift"
            with pytest.raises(RecoveryIncompatible):
                await fetch(new)
            source.value = "missing"
            with pytest.raises(RecoveryResourceMissing):
                await fetch(new)
            changed = MaterialSnapshot.create(
                key=key(1),
                mode=mode,
                provider_version="1",
                payload={"version": 4},
                content_digest=saved.content_digest,
            )
            with pytest.raises(CheckpointConflict):
                await new.commit(changed)
        elif mode == Mode.SNAPSHOT:
            source.value = "changed"
            assert await fetch(new) == "first" and source.seen == 1
        else:
            source.value = "changed"
            assert saved is None and await fetch(new) == "changed"
            return
        access.allowed = False
        with pytest.raises(PermissionError):
            await fetch(new)
        assert await new.load(key(1)) == saved

    backend(check)


def test_explicit_authorization_and_strategy_identity():
    source = Source()
    spec = ProviderSpec(
        "doc", source, mode=Mode.SNAPSHOT, codec=source, fingerprint=lambda *_: "same"
    )
    with pytest.raises(ContextError):
        ContextCollector((spec,))
    with pytest.raises(ContextError):
        ContextCollector(
            (
                replace(
                    spec,
                    mode=Mode.VERSIONED,
                    provider=source.provide,
                    public_material=True,
                ),
            )
        )

    def identity(p):
        return ContextPipeline(ContextPipelineSpec(providers=(p,))).recovery_identity()

    access = Access()
    secured = replace(spec, authorizer=access)
    original = identity(secured)
    access.version = "2"
    assert (
        identity(secured) != original != identity(replace(spec, public_material=True))
    )


def test_database_rejects_corruption(database):
    from ai_read_harness.storage.postgres import PostgresRunRepository
    from psycopg import sql

    async def check(store, dsn):
        await store.migrate()
        repo = PostgresRunRepository(store)
        owner = await start(repo)
        recovery = bind(repo, owner)
        await recovery.commit(snapshot("a"))
        async with store.transaction() as cur:
            await cur.execute(
                sql.SQL("UPDATE {} SET provider_version='changed'").format(
                    sql.Identifier(store.schema, "material_snapshots")
                )
            )
        with pytest.raises(InvalidCheckpoint):
            await recovery.commit(snapshot("b"))

    database(check)


def test_unreadable_snapshot_does_not_claim_position(backend):
    async def check(repo, other):
        source = Source()
        source.decode = lambda payload: ProviderResult(
            candidates=(ContextCandidate("id", "summary", "source", 0, "different"),)
        )
        spec = ProviderSpec(
            "doc",
            source,
            mode=Mode.SNAPSHOT,
            codec=source,
            fingerprint=lambda *_: "same",
            public_material=True,
        )
        handle = bind(repo, await start(repo))
        with pytest.raises(RecoveryIncompatible):
            await ContextCollector((spec,)).collect(
                SimpleNamespace(run=handle.context, step=1), material_recovery=handle
            )
        assert await handle.load(key(1)) is None

    backend(check)
