import asyncio
import os
from contextlib import asynccontextmanager
from unittest.mock import Mock

import httpx
import pytest
from fastapi import Depends
from pydantic import ValidationError

from app.bootstrap.api import create_app
from app.config import Settings
from app.shared.auth import get_current_user_id


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch):
    for key in Settings.model_fields:
        monkeypatch.delenv(key.upper(), raising=False)


def test_api_config_isolated_from_legacy_settings(monkeypatch):
    monkeypatch.setenv("DB_PORT", "invalid")
    monkeypatch.setenv("APP_PORT", "9010")
    config = Settings(_env_file=None)
    assert config.app_port == 9010
    assert config.app_database_url is None
    assert Settings(_env_file=None, app_port=8000).app_port == 8000
    with pytest.raises(ValidationError) as invalid:
        Settings(_env_file=None, app_database_url="https://user:password@localhost/db")
    assert "password" not in str(invalid.value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, app_port=65536)


async def test_document_providers_accept_environment_credentials(monkeypatch):
    monkeypatch.setenv("EMBEDDING_API_KEY", "embedding-key")
    monkeypatch.setenv("MINERU_TOKEN", "mineru-token")
    config = Settings(_env_file=None)
    from app.bootstrap.documents import providers

    async with providers(
        True,
        embedding_key=config.embedding_api_key,
        mineru_token=config.mineru_token,
    ) as external:
        index, ocr = external
        assert index.model == "dashscope-text-embedding-v3-1024"
        assert index.embedder.key.get_secret_value() == "embedding-key"
        assert ocr.key.get_secret_value() == "mineru-token"


async def test_minimal_api_without_workers_or_database():
    factory = Mock(side_effect=AssertionError("Unexpected connection"))
    app = create_app(Settings(_env_file=None), database_factory=factory)
    tasks = asyncio.all_tasks()
    async with app.router.lifespan_context(app):
        assert not hasattr(app.state, "harness_store")
        assert asyncio.all_tasks() == tasks
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/health", headers={"X-Request-Id": "health-1"})
            assert response.json() == {"status": "ok"}
            assert response.headers["X-Request-Id"] == "health-1"
            for path in ("/api/v1/runs", "/api/v1/books"):
                response = await client.post(path)
                assert response.status_code == 404
                assert response.json()["code"] == "NOT_FOUND"
    factory.assert_not_called()


@pytest.mark.parametrize("development", [False, True])
async def test_identity_requires_explicit_development_mode(development):
    app = create_app(Settings(_env_file=None, app_dev_auth=development))

    @app.get("/identity")
    async def identity(user: str = Depends(get_current_user_id)):
        return user

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for headers in (
            [],
            [("X-User-Id", " ")],
            [("X-User-Id", "a"), ("X-User-Id", "b")],
        ):
            assert (await client.get("/identity", headers=headers)).status_code == 401
        response = await client.get("/identity", headers={"X-User-Id": "u1"})
        if development:
            assert response.json() == "u1"
        else:
            assert response.status_code == 401
            assert response.json()["code"] == "UNAUTHORIZED"


async def test_lifespan_releases_store_on_failure_and_restart():
    events = []
    store = object()

    @asynccontextmanager
    async def database(url):
        assert url == settings.app_database_url
        events.append("open")
        try:
            yield store
        finally:
            assert not hasattr(app.state, "harness_store")
            events.append("close")

    settings = Settings(_env_file=None, app_database_url="postgresql://localhost/test")
    app = create_app(settings, database_factory=database)
    with pytest.raises(RuntimeError, match="shutdown"):
        async with app.router.lifespan_context(app):
            assert app.state.harness_store is store
            raise RuntimeError("shutdown")
    async with app.router.lifespan_context(app):
        assert app.state.harness_store is store
    assert events == ["open", "close"] * 2


async def test_partial_startup_failure_closes_database(monkeypatch):
    from app.infrastructure import database

    events = []

    class Incompatible:
        async def check_compatibility(self):
            raise RuntimeError("incompatible")

    @asynccontextmanager
    async def connect(dsn):
        try:
            yield Incompatible()
        finally:
            events.append("closed")

    monkeypatch.setattr(database.PostgresStore, "connect", connect)
    app = create_app(
        Settings(_env_file=None, app_database_url="postgresql://localhost/test")
    )
    with pytest.raises(RuntimeError, match="incompatible"):
        async with app.router.lifespan_context(app):
            pytest.fail("Must not serve during a failed startup")
    assert events == ["closed"]
    assert not hasattr(app.state, "harness_store")


def test_postgres_cold_start():
    # This separate opt-in database must be empty. Never migrate the configured App DB.
    dsn = os.environ.get("TEST_EMPTY_APP_POSTGRES_URL")
    if not dsn:
        pytest.skip("Requires a disposable, empty test database")
    from ai_read_harness.storage.postgres import PostgresStore, SchemaMismatch
    from psycopg_pool import PoolClosed

    async def exercise():
        app = create_app(Settings(_env_file=None, app_database_url=dsn))
        with pytest.raises(SchemaMismatch):
            async with app.router.lifespan_context(app):
                pytest.fail("Unexpected existing schema")
        async with PostgresStore.connect(dsn) as store:
            assert await store.current_version() == 0
            version = await store.migrate()
        async with app.router.lifespan_context(app):
            running = app.state.harness_store
            assert await running.current_version() == version
        with pytest.raises(PoolClosed):
            await running.current_version()

    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(exercise())
