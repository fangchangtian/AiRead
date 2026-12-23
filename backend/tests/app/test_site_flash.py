from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ai_read_harness.models import ModelRequest, ModelMessage
from ai_read_harness.models.exceptions import InvalidModelRequest
from app.bootstrap.api import create_app
from app.config import Settings
from app.infrastructure.deepseek import DeepSeekConfig, DeepSeekModelAdapter
from app.infrastructure.postgres.quota import GuestLimit, check_admission


def test_site_mode(monkeypatch):
    options = dict(
        _env_file=None,
        app_guest_origin="http://101.200.122.106",
        app_http_ip_test=True,
        app_books_enabled=True,
        app_reading_model="site-flash",
        app_daily_budget_fen=500,
        app_call_reserve_fen=8,
        deepseek_api_key=None,
    )
    monkeypatch.setattr(Path, "read_text", lambda *a, **kw: "sk-synthetic-fixture")
    app = create_app(Settings(**options))
    assert app.state.reader_mode == "deepseek"
    assert "/reading/key" not in app.openapi()["paths"]
    for diff in [
        dict(app_reading_model="byok"),
        dict(app_call_reserve_fen=7),
        dict(app_daily_budget_fen=501),
        dict(app_debug=True),
        dict(deepseek_api_key="dummy"),
    ]:
        with pytest.raises(ValueError):
            create_app(Settings(**(options | diff)))


async def test_site_bounds():
    reserve = AsyncMock()
    model = DeepSeekModelAdapter(
        None, DeepSeekConfig(api_key="fake"), reserve=reserve, site_flash=True
    )
    assert model.capabilities("deepseek-flash").context_window == 20_000 + 4096
    for name, n, m in [
        ("deepseek-flash", 20001, 4096),
        ("deepseek-flash", 5, 4097),
        ("deepseek-v4-pro", 5, 4096),
    ]:
        request = ModelRequest(
            model=name,
            messages=(ModelMessage(role="user", content="a" * n),),
            max_output_tokens=m,
        )
        with pytest.raises(InvalidModelRequest):
            await model.invoke(request, timeout_seconds=3)
    reserve.assert_not_awaited()


async def test_no_daily_question_count_limit():
    conn = AsyncMock()
    task = SimpleNamespace(user_id="guest_a", ordering_key="s", task_type="reading.ask")
    cursor = conn.execute.return_value
    cursor.fetchone.return_value = (100, False)
    await check_admission(conn, task)
    cursor.fetchone.return_value = (100, True)
    with pytest.raises(GuestLimit):
        await check_admission(conn, task)
    task.task_type = "books.ingest"
    with pytest.raises(GuestLimit):
        await check_admission(conn, task)
