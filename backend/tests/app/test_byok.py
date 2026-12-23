from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr
from ai_read_harness.assembly import memory_runtime
from ai_read_harness.run.service import RunService
from ai_read_harness.run.result import RunCompleted
from app.bootstrap import byok, books
from app.bootstrap.api import create_app
from app.config import Settings
from app.shared.auth import get_current_user_id
from app.reading.models import InvalidReading
from tests.app.reading.test_agent import Store, question, snapshot

DUMMY = "sk-synthetic-only-0001"


def config(**changes):
    return Settings(
        **(
            dict(
                _env_file=None,
                app_books_enabled=True,
                app_guest_origin="https://demo.example",
                app_reading_model="byok",
                deepseek_api_key=None,
                app_debug=False,
                app_dev_auth=False,
            )
            | changes
        )
    )


def test_closed_defaults():
    for change in [
        dict(app_guest_origin=None),
        dict(app_debug=True),
        dict(deepseek_api_key=SecretStr(DUMMY)),
        dict(app_http_ip_test=True, app_guest_origin="http://101.200.122.106"),
    ]:
        with pytest.raises(ValueError):
            create_app(config(**change))
    assert (
        "/reading/key"
        not in create_app(config(app_reading_model="disabled")).openapi()["paths"]
    )


async def test_key_endpoints(monkeypatch):
    app = create_app(config())
    keys = app.state.keys = byok.GuestKeys(None)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://demo.example"
    ) as client:
        path = "/reading/key"
        assert (
            await client.put(
                path, json={"key": DUMMY}, headers={"Origin": "https://other.example"}
            )
        ).status_code == 401
        app.dependency_overrides[get_current_user_id] = lambda: "guest_a"
        bad = await client.put(path, json={"key": "wrong"})
        assert bad.status_code == 409 and "wrong" not in bad.text
        saved = await client.put(path, json={"key": DUMMY})
        assert saved.status_code == 200 and DUMMY not in saved.text
        generation = saved.json()["data"]["generation"]
        assert DUMMY not in (await client.get(path)).text
        app.dependency_overrides[get_current_user_id] = lambda: "guest_b"
        assert (await client.get(path)).json()["data"]["generation"] is None
        await client.delete(path)
        with pytest.raises(byok.KeyRequired):
            keys.require("guest_b", generation)
        old = keys.adapter("guest_a", generation)
        keys.put("guest_a", SecretStr("sk-synthetic-only-0002"))
        with pytest.raises(byok.KeyRequired):
            await old._reserve()
        fresh = keys.status("guest_a")["generation"]
        monkeypatch.setattr(
            byok, "monotonic", lambda: keys.entries["guest_a"].until + 1
        )
        with pytest.raises(byok.KeyRequired):
            keys.require("guest_a", fresh)
        app.dependency_overrides[get_current_user_id] = lambda: "guest_a"
        assert (await client.delete(path)).status_code == 200
        assert not keys.entries


async def test_guest_workflow(monkeypatch):
    sent = []

    def transport(req):
        assert req.headers["authorization"] == "Bearer " + DUMMY
        assert str(req.url) == "https://api.deepseek.com/chat/completions"
        assert DUMMY.encode() not in req.content
        sent.append(True)
        return httpx.Response(
            200,
            text='data: {"choices":[{"index":0,"delta":{"content":"hello"},"finish_reason":null}]}\n\ndata: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\ndata: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14}}\n\ndata: [DONE]\n\n',
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        keys = byok.GuestKeys(client)
        keys.put("u", SecretStr(DUMMY))
        generation = keys.status("u")["generation"]
        runtime = memory_runtime()
        lib, service, bindings = books.bind_books(
            None, guest_keys=keys, runtime=runtime
        )
        monkeypatch.setattr(books, "freeze", AsyncMock())
        admit = bindings.admissions["reading.ask"]
        with pytest.raises(byok.KeyRequired):
            await admit(None, SimpleNamespace(user_id="u", input={}))
        q = question(key_generation=generation)
        await admit(None, SimpleNamespace(user_id="u", input=q.model_dump()))
        store = Store()
        flow = bindings.definitions["reading.ask"].workflow
        from dataclasses import replace

        flow = replace(
            flow,
            service=replace(service, sessions=store, books=replace(lib, store=store)),
        )
        frozen = snapshot(q)
        assert DUMMY not in frozen.model_dump_json()
        result = await RunService(runtime=runtime).run(workflow=flow, input=frozen)
        assert isinstance(result, RunCompleted) and result.output.answer == "hello"
        keys.close()
        ctx = SimpleNamespace(
            ensure_active=AsyncMock(),
            run_context=SimpleNamespace(run_id="test", attempt=2),
        )
        with pytest.raises(byok.KeyRequired):
            await flow.resume(frozen, context=ctx)
        with pytest.raises(InvalidReading):
            await replace(flow, guest_adapter=None, model=object()).resume(
                frozen, context=ctx
            )
        assert len(sent) == 1
