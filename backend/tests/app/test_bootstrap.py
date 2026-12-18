from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI

from app.bootstrap import api
from app.bootstrap import reading as reading_bootstrap
from app.core.settings import RuntimeSettings


def test_runtime_environment_overrides_yaml(monkeypatch):
    monkeypatch.delenv("READING_TURN_TIMEOUT_SECONDS", raising=False)
    assert RuntimeSettings(_env_file=None).turn_timeout_seconds == 45
    monkeypatch.setenv("READING_TURN_TIMEOUT_SECONDS", "12")
    assert RuntimeSettings(_env_file=None).turn_timeout_seconds == 12


async def test_lifespan_closes_partial_startup_resources(monkeypatch):
    storage = SimpleNamespace(start=AsyncMock(), aclose=AsyncMock())
    queue = SimpleNamespace(start=AsyncMock(side_effect=RuntimeError("queue failed")), aclose=AsyncMock())
    locks = SimpleNamespace(dispose=AsyncMock())
    close_database = AsyncMock()
    release_checkpoint = AsyncMock()

    @asynccontextmanager
    async def checkpointer():
        try:
            yield object()
        finally:
            await release_checkpoint()

    monkeypatch.setattr(reading_bootstrap, "build_object_storage", lambda _: storage)
    monkeypatch.setattr(reading_bootstrap, "build_ingest_queue", lambda _: queue)
    monkeypatch.setattr(reading_bootstrap, "create_async_engine", lambda *args, **kwargs: locks)
    monkeypatch.setattr(reading_bootstrap, "check_database", AsyncMock())
    monkeypatch.setattr(reading_bootstrap, "close_database", close_database)
    monkeypatch.setattr(reading_bootstrap, "open_checkpointer", checkpointer)

    app = FastAPI()
    with pytest.raises(RuntimeError, match="queue failed"):
        async with api.lifespan(app):
            pytest.fail("Startup should have failed before serving requests")
    for closed in (storage.aclose, queue.aclose, locks.dispose, release_checkpoint, close_database):
        closed.assert_awaited_once()
    assert not hasattr(app.state, "reading_service")
