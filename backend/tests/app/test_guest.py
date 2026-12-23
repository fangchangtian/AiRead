import asyncio
import json
import os
import httpx
import pytest
from pydantic import SecretStr, ValidationError
from ai_read_harness.exceptions import ModelError
from ai_read_harness.assembly import memory_runtime
from ai_read_harness.agent import AgentRunner
from ai_read_harness.agent.strategies.react import REACT
from ai_read_harness.runtime.execution import AgentExecutionFactory
from ai_read_harness.run.service import RunService
from ai_read_harness.run.result import RunCompleted
from app.books.service import Library
from app.bootstrap.api import create_app
from app.bootstrap.migrate import migrate
from app.config import Settings
from app.infrastructure.deepseek import DeepSeekConfig, DeepSeekModelAdapter
from app.infrastructure.postgres.database import open_app_pool
from app.infrastructure.postgres.quota import DailyBudget
from app.reading.service import ReadingService
from app.reading.workflow import ReadingWorkflow
from tests.app.reading.test_agent import Store, question, snapshot


def test_explicit_http_ip_trial():
    opts = dict(
        _env_file=None,
        app_guest_origin="http://101.200.122.106",
        app_books_enabled=True,
        deepseek_api_key=None,
    )
    with pytest.raises(ValidationError):
        Settings(**opts)
    settings = Settings(**opts, app_http_ip_test=True)
    assert create_app(settings).state.reader_mode == "disabled"
    with pytest.raises(ValueError):
        create_app(settings.model_copy(update={"deepseek_api_key": SecretStr("dummy")}))
    with pytest.raises(ValueError):
        create_app(
            settings.model_copy(update={"app_reading_model": "deepseek-v4-flash"})
        )


def test_guest_config():
    options = dict(
        _env_file=None,
        app_guest_origin="https://demo.example",
        app_books_enabled=True,
        app_dev_auth=False,
        app_reading_model="disabled",
    )
    with pytest.raises(ValueError):
        create_app(Settings(**(options | dict(app_dev_auth=True))))
    with pytest.raises(ValidationError):
        Settings(**(options | dict(app_guest_origin="http://public.example")))
    with pytest.raises(ValueError):
        create_app(
            Settings(
                **(
                    options
                    | dict(
                        app_reading_model="deepseek-v4-flash", app_daily_budget_fen=0
                    )
                )
            )
        )


async def test_react_stream():
    sent = []
    reservations = []

    async def reserve():
        reservations.append(1)

    def transport(req):
        assert str(req.url) == "https://api.deepseek.com/chat/completions"
        assert req.headers["authorization"] == "Bearer offline"
        body = json.loads(req.content)
        assert body["stream"] and len(body["tools"]) == 3
        sent.append(body)
        assert len(sent) == len(reservations)
        if len(sent) == 1:
            fragments = [
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call1",
                            "type": "function",
                            "function": {"name": "book__read", "arguments": "{"},
                        }
                    ]
                },
                {"tool_calls": [{"index": 0, "function": {"arguments": '"start":0}'}}]},
            ]
            reason = "tool_calls"
        else:
            assert body["messages"][-1]["tool_call_id"] == "call1"
            assert "可读" in body["messages"][-1]["content"]
            fragments = [{"content": "已读"}]
            reason = "stop"
        chunks = [
            dict(choices=[dict(index=0, delta=d, finish_reason=None)])
            for d in fragments
        ]
        chunks.extend(
            [
                dict(choices=[dict(index=0, delta={}, finish_reason=reason)]),
                dict(
                    choices=[],
                    usage={
                        "prompt_tokens": 10,
                        "completion_tokens": 4,
                        "total_tokens": 14,
                    },
                ),
            ]
        )
        return httpx.Response(
            200,
            text="".join("data: " + json.dumps(c) + "\n\n" for c in chunks)
            + "data: [DONE]\n\n",
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        runtime = memory_runtime()
        store = Store()
        flow = ReadingWorkflow(
            ReadingService(store, Library(store, None)),
            AgentRunner(graph=REACT, host=AgentExecutionFactory(runtime=runtime)),
            DeepSeekModelAdapter(
                client, DeepSeekConfig(api_key="offline"), reserve=reserve
            ),
            "deepseek-v4-flash",
        )
        result = await RunService(runtime=runtime).run(
            workflow=flow, input=snapshot(question())
        )
        assert isinstance(result, RunCompleted), result
        assert result.output.answer == "已读" and len(sent) == 2
        assert result.output.usage.total_tokens == 28


def test_pg_budget(monkeypatch):
    url = os.getenv("TEST_GUEST_POSTGRES_URL")
    if not url:
        pytest.skip("needs isolated PostgreSQL")

    async def exercise():
        secret = SecretStr(url)
        await migrate(secret)
        await migrate(secret)
        async with open_app_pool(secret) as pool:
            budget = DailyBudget(pool, 10, 3)
            results = await asyncio.gather(
                *(budget() for i in range(10)), return_exceptions=True
            )
            assert results.count(None) == 3
            assert sum(isinstance(r, ModelError) for r in results) == 7
        app = create_app(
            Settings(
                _env_file=None,
                app_database_url=secret,
                app_dev_auth=False,
                app_guest_origin="https://example.org",
                app_books_enabled=True,
                app_reading_model="disabled",
            )
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://example.org",
                headers={"Origin": "https://example.org", "X-Reader-Bootstrap": "1"},
            ) as c,
        ):
            ident = await c.get("/books/workspace/identity")
            cookie = ident.headers["set-cookie"].lower()
            assert (
                "secure" in cookie
                and "httponly" in cookie
                and "samesite=strict" in cookie
            )
            for i in range(6):
                response = await c.post(
                    "/books",
                    files={"file": ("test.txt", str(i).encode(), "text/plain")},
                )
                if i < 5:
                    assert response.is_success
                    book = response.json()["data"]["book_id"]
                else:
                    assert response.is_client_error

            async def post(i):
                return await c.post(
                    "/tasks",
                    json={"task_type": "books.ingest", "input": {"book_id": book}},
                    headers={"Idempotency-Key": str(i)},
                )

            responses = await asyncio.gather(*(post(i) for i in range(21)))
            assert sum(r.status_code == 202 for r in responses) == 20
            assert sum(r.status_code == 429 for r in responses) == 1
            i = next(i for i, r in enumerate(responses) if r.status_code == 202)
            assert (await post(i)).json()["data"] == responses[i].json()["data"]

            # Publish a synthetic edition after the first guest has signed in.
            from app.infrastructure.postgres import books
            from hashlib import sha256
            from types import SimpleNamespace

            store = app.state.task_runtime.books.store
            payload = b"test edition"
            monkeypatch.setattr(books, "_DEFAULT_DIGEST", sha256(payload).hexdigest())
            original = await store.upload(
                "editor", "test.docx", "test", "docx", payload
            )
            version = "a" * 64
            await store.stage(
                "editor",
                original.book_id,
                version,
                {"text": "师说", "pages": [0], "chapters": []},
                "index",
                "recipe",
                b"chunks",
            )
            async with store.pool.connection() as conn:
                await books.publish_book(
                    conn,
                    SimpleNamespace(
                        input={"book_id": original.book_id},
                        user_id="editor",
                        result={
                            "book_id": original.book_id,
                            "version_id": version,
                            "index_id": "index",
                        },
                    ),
                )
            await c.get("/books/workspace/identity")
            assert len((await c.get("/books")).json()["data"]) == 5
            previous = original.book_id
            for _ in range(2):
                c.cookies.clear()
                for _ in range(2):
                    assert (await c.get("/books/workspace/identity")).is_success
                [default] = (await c.get("/books")).json()["data"]
                assert default["title"] == "韩昌黎文集"
                assert default["book_id"] != previous
                assert (await c.get(f"/books/{previous}")).status_code == 404
                previous = default["book_id"]
                async with store.pool.connection() as conn:
                    owner, size = await (
                        await conn.execute(
                            "SELECT user_id,octet_length(source) FROM ai_read_app.books WHERE book_id=%s",
                            (previous,),
                        )
                    ).fetchone()
                assert size == 0
                doc, body, index = await store.document(owner, previous, search=True)
                assert (
                    doc.book_id == previous and body == "师说" and index[2] == b"chunks"
                )
                assert await store.published_length(owner, previous, version) == 2
                assert (await store.source(owner, previous))[1] == payload
                for n in range(5):
                    await store.upload(owner, "a.txt", "a", "txt", str(n).encode())

    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(exercise())
