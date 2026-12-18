import asyncio
import os
from uuid import uuid4

import pytest
from ai_read_harness.storage.memory import InMemoryRunRepository, MemoryStore


@pytest.fixture
def database():
    pytest.importorskip("psycopg")
    pytest.importorskip("psycopg_pool")
    from ai_read_harness.storage.postgres import PostgresStore
    from psycopg import sql
    from psycopg_pool import PoolClosed

    dsn = os.getenv("TEST_HARNESS_POSTGRES_URL")
    if not dsn:
        pytest.skip("Set TEST_HARNESS_POSTGRES_URL to a disposable PostgreSQL database")

    async def run(test):
        name = 'harness_test_"' + uuid4().hex
        async with PostgresStore.connect(dsn, schema=name) as store:
            try:
                await test(store, dsn)
            finally:
                async with store.transaction() as cur:
                    await cur.execute(
                        sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(
                            sql.Identifier(name)
                        )
                    )
        with pytest.raises(PoolClosed):
            await store.current_version()

    def execute(test):
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            runner.run(run(test))

    return execute


@pytest.fixture(params=["memory", "postgres"])
def backend(request):
    if request.param == "memory":

        def execute(test):
            store = MemoryStore()
            asyncio.run(
                test(InMemoryRunRepository(store), store.management_repository())
            )
    else:
        database = request.getfixturevalue("database")

        def execute(test):
            async def check(store, dsn):
                from ai_read_harness.storage.postgres import PostgresRunRepository

                await store.migrate()
                await test(PostgresRunRepository(store), store.management_repository())

            database(check)

    return execute


@pytest.fixture
def agent():
    from ai_read_harness.agent.config import AgentConfig, AgentLimits
    from ai_read_harness.agent.identity import build_input_identity
    from ai_read_harness.agent.input import AgentInput
    from ai_read_harness.context import ContextPipeline
    from ai_read_harness.models import ModelBehavior, ModelCapabilities, ModelSettings
    from ai_read_harness.run.context import RunContext
    from ai_read_harness.tools import ToolRegistry

    def agent(task="test", *, registry=None, context=None, allowed_tools=()):
        config = AgentConfig(
            name="reader",
            allowed_tools=allowed_tools,
            instructions="role",
            model_settings=ModelSettings(model="m", max_output_tokens=12),
            limits=AgentLimits(max_steps=3),
            model_timeout_seconds=15,
            default_tool_timeout_seconds=8,
        )
        identity = build_input_identity(
            config=config,
            input=AgentInput(task=task),
            view=(registry if registry is not None else ToolRegistry()).view(
                context or RunContext(run_id="r", attempt=1, deadline=None),
                allowed_names=allowed_tools,
            ),
            context_builder=ContextPipeline(),
            graph_name="test",
            graph_version="1",
            behavior=ModelBehavior(
                provider="local",
                behavior_version="1",
                counting_version="1",
                generation={},
            ),
            capabilities=ModelCapabilities(context_window=500, supports_tools=True),
            resource_scope={"resource": "book"},
        )
        return dict(config=config, identity=identity)

    return agent
