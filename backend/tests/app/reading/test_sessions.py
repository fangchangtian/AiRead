import asyncio
import os
from pathlib import Path
from psycopg import AsyncConnection
from dataclasses import replace

import httpx
import pytest
from pydantic import SecretStr, ValidationError
from psycopg.errors import ForeignKeyViolation
from ai_read_harness.agent.result import AgentCompleted, AgentStopped, AgentUsage
from ai_read_harness.agent.stopping import AgentStopReason
from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.scheduler import SchedulerConfig
from ai_read_harness.storage.postgres import PostgresStore
from ai_read_harness.workflows import PydanticInputCodec

from app.bootstrap import books
from app.bootstrap.api import create_app
from app.config import Settings
from app.infrastructure.postgres.database import migrate_app
from app.reading.models import Question, Branch, ReadingInput


class ResultCodec:
    version = "1"

    def encode(self, value):
        return value.model_dump(mode="json")

    def decode(self, payload):
        from ai_read_harness.contracts import canonical_json

        model = AgentCompleted if "answer" in payload else AgentStopped
        return model.model_validate_json(canonical_json(payload))


class Reader:
    identity = WorkflowIdentity(name="test.reading", version="1")
    input_codec = PydanticInputCodec(ReadingInput, version="1")
    output_codec = ResultCodec()

    def __init__(self):
        self.calls = []
        self.start = asyncio.Event()
        self.release = asyncio.Event()

    async def run(self, input, *, context):
        self.calls.append(input)
        q = input.request.question
        if q == "wait":
            self.start.set()
            await self.release.wait()
        if q == "fail":
            raise RuntimeError("simulated")
        usage = AgentUsage(steps=1, reported_tokens=1, unknown_usage_steps=0)
        if q == "stop":
            return AgentStopped(reason=AgentStopReason.STEP_LIMIT, usage=usage)
        return AgentCompleted(answer="answer:" + q, usage=usage)

    async def resume(self, input, *, context):
        return await self.run(input, context=context)


@pytest.mark.parametrize(
    "updates",
    [
        {"question": "  "},
        {"question": "bad\x00"},
        {"history": []},
        {"selection": dict(book_id="b", version_id="v", start=0, end=0)},
        {"position": dict(book_id="b", version_id="v", start=1, end=2)},
    ],
)
def test_invalid_question(updates):
    with pytest.raises(ValidationError):
        Question.model_validate(
            dict(session_id="s", version_id="v", question="q") | updates
        )


@pytest.mark.parametrize(
    "body",
    [
        {"mode": "edit"},
        {"mode": "regenerate", "question": "x"},
        {"mode": "fork", "question": "x"},
    ],
)
def test_invalid_branch(body):
    with pytest.raises(ValidationError):
        Branch(turn_id="a", **body)


def test_reading_postgres(monkeypatch):
    dsn = os.environ.get("TEST_READING_POSTGRES_URL")
    if not dsn:
        pytest.skip("Requires a disposable empty reading database")
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(exercise(dsn, monkeypatch))


async def exercise(dsn, monkeypatch):
    async with PostgresStore.connect(dsn) as store:
        await store.migrate()
    # Reproduce the exact pre-reading App schema and exercise the v3 upgrade.
    migrations = (
        Path(__file__).resolve().parents[3] / "app/infrastructure/postgres/migrations"
    )
    async with await AsyncConnection.connect(dsn) as conn:
        for script in ("0001_tasks.sql", "0002_handoff.sql", "0003_books.sql"):
            await conn.execute((migrations / script).read_text(encoding="utf-8"))
    await migrate_app(SecretStr(dsn))
    await migrate_app(SecretStr(dsn))
    reader = Reader()
    bind = books.bind_books
    rollback = asyncio.Event()
    allow = asyncio.Event()

    publishing, proceed = asyncio.Event(), asyncio.Event()
    attempts = []

    async def writer(conn, task):
        if task.input["question"] == "recheck" and task.task_id not in attempts:
            from app.tasks.delivery import DeliveryRejected

            attempts.append(task.task_id)
            raise DeliveryRejected()
        if task.input["question"].startswith("fault-"):
            attempts.append(task.task_id)
            publishing.set()
            await proceed.wait()
        await books.publish_turn(conn, task)
        if task.input["question"] == "wait":
            if not rollback.is_set():
                rollback.set()
                raise RuntimeError("rollback after inserting history")
            await allow.wait()

    def fast(*args, **kwargs):
        library, reading, bindings = bind(*args, **kwargs)
        return (
            library,
            reading,
            replace(
                bindings,
                scheduler=SchedulerConfig(poll_interval_seconds=0.03),
                writers={**bindings.writers, "reading.ask": writer},
            ),
        )

    monkeypatch.setattr(books, "bind_books", fast)
    app = create_app(
        Settings(
            _env_file=None,
            app_database_url=dsn,
            app_dev_auth=True,
            app_books_enabled=True,
        ),
        reading_factory=lambda library: reader,
    )
    alice = {"X-User-Id": "alice"}
    bob = {"X-User-Id": "bob"}
    async with (
        asyncio.timeout(40),
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http,
    ):
        sessions = "/reading/sessions"
        assert (await http.get(sessions, params={"book_id": "a"})).status_code == 401
        http.headers.update(alice)

        async def post(path, key, data, status=200, headers=None):
            res = await http.post(
                path, json=data, headers={"Idempotency-Key": key, **(headers or {})}
            )
            assert res.status_code == status, res.text
            return res.json()["data"]

        async def task(key, data, kind="reading.ask"):
            return (await post("/tasks", key, dict(task_type=kind, input=data), 202))[
                "task_id"
            ]

        async def finish(t, status="succeeded"):
            async with asyncio.timeout(10):
                while True:
                    snapshot = (await http.get("/tasks/" + t)).json()["data"]
                    if snapshot["status"] not in (
                        "running",
                        "queued",
                        "finalizing",
                        "cancelling",
                    ):
                        assert snapshot["status"] == status, snapshot
                        return snapshot["result"]
                    await asyncio.sleep(0.04)

        async def history(s):
            res = await http.get(f"{sessions}/{s}/history")
            assert res.status_code == 200, res.text
            return res.json()["data"]

        book = (
            await http.post(
                "/books",
                files={"file": ("book.txt", "原文第一章".encode(), "text/plain")},
            )
        ).json()["data"]["book_id"]
        source = {"book_id": book}
        version = (await finish(await task("ingest", source, "books.ingest")))[
            "version_id"
        ]
        first, second = await asyncio.gather(
            post(sessions, "s", source), post(sessions, "s", source)
        )
        assert first == second
        root = first["session_id"]
        other = (await post(sessions, "s2", source))["session_id"]
        assert len((await http.get(sessions, params=source)).json()["data"]) == 2
        await post(sessions, "s", source, 404, bob)
        assert (
            await http.get(f"{sessions}/{root}/history", headers=bob)
        ).status_code == 404
        pos = dict(book_id=book, version_id=version, start=1, end=1)
        progress = "/reading/progress/" + book
        assert (await http.put(progress, json=pos)).status_code == 200
        request = dict(
            session_id=root,
            version_id=version,
            question="wait",
            position=pos,
            selection={**pos, "end": 3},
        )
        for bad in [dict(book_id="other"), dict(version_id="wrong"), dict(end=999)]:
            await post(
                "/tasks",
                "bad",
                dict(
                    task_type="reading.ask",
                    input={**request, "selection": {**pos, "end": 3, **bad}},
                ),
                422,
            )
        await post(
            "/tasks", "bad", dict(task_type="reading.ask", input=request), 404, bob
        )
        # Workspace endpoints must enforce the same owner and version as the turn.
        mark = "/reading/highlights"
        key = await post(
            mark, "mark", dict(anchor=request["selection"], comment="批注")
        )
        await post(mark, "invalid", dict(anchor={**pos, "end": 999}), 422)
        assert (await http.delete(mark + "/" + key, headers=bob)).status_code == 404
        assert (
            await http.get(
                mark, params=dict(book_id=book, version_id=version), headers=bob
            )
        ).status_code == 404
        assert (
            await http.get(
                f"/books/{book}/text", params=dict(version_id=version), headers=bob
            )
        ).status_code == 404
        assert (
            await http.get(
                f"/books/{book}/pages/0", params=dict(version_id=version), headers=bob
            )
        ).status_code == 404
        assert (
            await http.patch(f"{sessions}/{root}", json={"archived": True}, headers=bob)
        ).status_code == 404
        assert (
            await http.get(f"{sessions}/{root}/queue", headers=bob)
        ).status_code == 404
        assert (await http.delete(mark + "/" + key)).is_success
        t1 = await task("first", request)
        assert (
            await http.get(f"/reading/tasks/{t1}/events", headers=bob)
        ).status_code == 404
        assert await task("first", request) == t1
        await asyncio.wait_for(reader.start.wait(), 6)
        t2 = await task("next", {**request, "question": "next"})
        cancelled = await task("cancel", {**request, "question": "cancel"})
        await post("/tasks/" + cancelled + "/cancel", "cancel-1", {}, 202)
        await finish(cancelled, "cancelled")
        moved = {**pos, "start": 4, "end": 4}
        assert (await http.put(progress, json=moved)).status_code == 200
        assert (await http.get(progress)).json()["data"]["position"] == moved
        await finish(
            await task(
                "parallel", {**request, "session_id": other, "question": "parallel"}
            )
        )
        assert not await history(root)
        reader.release.set()
        await asyncio.wait_for(rollback.wait(), 6)
        try:
            assert not await history(root)
            assert [x.request.question for x in reader.calls] == ["wait", "parallel"]
            assert (await http.get("/tasks/" + t1)).json()["data"][
                "status"
            ] == "finalizing"
        finally:
            allow.set()
        a, b = await finish(t1), await finish(t2)
        turns = await history(root)
        assert [t["turn_id"] for t in turns] == [a["turn_id"], b["turn_id"]]
        assert reader.calls[-1].request.position.start == 1
        assert [t.task_id for t in reader.calls[-1].history] == [t1]
        assert turns[1]["selection"] == request["selection"]
        for q, status in [("fail", "failed"), ("stop", "stopped")]:
            await finish(await task(q, {**request, "question": q}), status)
        assert await history(root) == turns

        async def branch(parent, key, body, status=200):
            return await post(f"{sessions}/{parent}/branches", key, body, status)

        fork = {"turn_id": a["turn_id"]}
        child = (await branch(root, "fork", fork))["session"]["session_id"]
        assert (await branch(root, "fork", fork))["session"]["session_id"] == child
        await branch(root, "fork", {"turn_id": b["turn_id"]}, 409)
        await branch(child, "wrong", {"turn_id": b["turn_id"]}, 404)
        await finish(await task("later", {**request, "question": "later"}))
        assert await history(child) == turns[:1]
        local = await finish(
            await task("local", {**request, "question": "local", "session_id": child})
        )
        nested = (await branch(child, "nested", dict(turn_id=local["turn_id"])))[
            "session"
        ]["session_id"]
        assert [t["question"] for t in await history(nested)] == ["wait", "local"]
        inherited = (await branch(nested, "ancestor", fork))["session"]["session_id"]
        assert await history(inherited) == turns[:1]
        await post(f"{sessions}/{root}/branches", "private", fork, 404, bob)
        edited = await branch(
            nested, "edit", {**fork, "mode": "edit", "question": "new"}
        )
        assert edited["draft"]["question"] == "new" and not await history(
            edited["session"]["session_id"]
        )
        again = await branch(
            root, "regen", dict(turn_id=b["turn_id"], mode="regenerate")
        )
        assert again["draft"]["question"] == "next"
        assert await history(again["session"]["session_id"]) == turns[:1]
        await finish(await task("regen-run", again["draft"]))
        assert len(await history(root)) == 3
        pool = app.state.task_runtime.reading.sessions.pool
        async with pool.connection() as conn:
            row = await (
                await conn.execute(
                    "SELECT count(*) FROM ai_read_app.reading_turns WHERE session_id=%s",
                    (nested,),
                )
            ).fetchone()
            assert row == (0,)
        with pytest.raises(ForeignKeyViolation):
            async with pool.connection() as conn:
                await conn.execute(
                    "DELETE FROM ai_read_app.reading_sessions WHERE session_id=%s",
                    (root,),
                )

        sid = (await post(sessions, "queue-recovery", source))["session_id"]

        def ask(text):
            return task(
                "recovery-" + text,
                dict(session_id=sid, version_id=version, question=text),
            )

        bad = await ask("[[quote:fake|unknown]]")
        good = await ask("next")
        await finish(bad, "failed")
        assert (await http.get("/tasks/" + bad)).json()["data"][
            "error_code"
        ] == "TASK_ANSWER_REJECTED"
        assert (await http.post(f"/tasks/{bad}/recheck")).status_code == 409
        await finish(good)
        assert [x["task_id"] for x in await history(sid)] == [good]

        blocked = await ask("recheck")
        later = await ask("after")
        await finish(blocked, "failed")
        assert (await http.get("/tasks/" + later)).json()["data"]["queue_blocked"]
        path = f"/tasks/{blocked}/recheck"
        assert (await http.post(path, headers=bob)).status_code == 404
        assert (await http.post(path)).status_code == 202
        await finish(blocked)
        await finish(later)
        assert (await http.post(path)).status_code == 409
        assert [x["task_id"] for x in await history(sid)] == [good, blocked, later]
        assert sum(c.request.question == "recheck" for c in reader.calls) == 1

    # Restart the composition root with the actual reading Workflow and offline adapter.
    from tests.app.reading.test_agent import Model
    import json

    class CitingModel(Model):
        async def invoke(self, request, **kwargs):
            result = await super().invoke(request, **kwargs)
            if request.messages[-1].role != "tool":
                return result
            data = json.loads(
                next(m.content for m in reversed(request.messages) if m.role == "user")
            )
            if data["task"] not in ("cite", "forged"):
                return result
            selected = data["references"][0]["citation_id"]
            read = json.loads(request.messages[-2].content)["output"]["citation_id"]
            hit = json.loads(request.messages[-1].content)["output"]["hits"][0][
                "citation_id"
            ]
            text = (
                f"摘录[[quote:{selected}|文]]，背景[[cite:{read}]][[cite:{hit}]]"
                "[[cite:unknown]]"
                if data["task"] == "cite"
                else f"[[quote:{selected}|伪造]]"
            )
            return result.model_copy(
                update={"message": result.message.model_copy(update={"content": text})}
            )

    model = CitingModel()
    app = create_app(
        Settings(
            _env_file=None,
            app_database_url=dsn,
            app_dev_auth=True,
            app_books_enabled=True,
        ),
        reading_model=(model, "offline"),
    )
    async with (
        asyncio.timeout(60),
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers=alice,
        ) as http,
    ):
        safe = {
            **request,
            "question": "解释选区",
            "reading_scope": "UP_TO_POSITION",
            "position": {**pos, "start": 3, "end": 3},
        }
        await post(
            "/tasks",
            "invalid-scope",
            dict(task_type="reading.ask", input={**safe, "position": pos}),
            422,
        )
        tid = await task("real", safe)
        answer = await finish(tid)
        assert answer["answer"] == "已读"
        assert await task("real", safe) == tid
        entries = await history(root)
        assert len(entries) == 4 and entries[-1]["reading_scope"] == "UP_TO_POSITION"
        assert len(model.requests) == 2 and len(model.requests[0].messages) == 2
        assert "一章" not in model.requests[-1].model_dump_json()
        refs = json.loads(model.requests[0].messages[1].content)["references"]
        assert refs[0]["char_start"] == 1 and refs[0]["char_end"] == 3
        assert refs[0]["citation_id"]
        draft = (
            await branch(
                root, "safe-regen", dict(mode="regenerate", turn_id=answer["turn_id"])
            )
        )["draft"]
        assert (
            draft["reading_scope"] == "UP_TO_POSITION"
            and draft["position"] == safe["position"]
        )
        await finish(await task("safe-next", safe))
        assert [m.content for m in model.requests[2].messages[1:3]] == [
            "解释选区",
            "已读",
        ]
        before = await history(root)
        await finish(await task("budget", {**safe, "question": "budget"}), "stopped")
        assert await history(root) == before
        count = len(model.requests)
        await finish(
            await task(
                "clarify", dict(session_id=root, version_id=version, question="clarify")
            )
        )
        assert len(model.requests) == count + 1
        assert (await history(root))[-1]["answer"] == "请指出段落。"
        assert all(
            "citation_id" not in ref
            for ref in json.loads(model.requests[-1].messages[-1].content)["references"]
        )
        cited = await finish(await task("cite", {**safe, "question": "cite"}))
        assert cited["answer"] == "摘录“文”[1]，背景[2][2]"
        assert cited["citation_warnings"] == ["UNVERIFIED_CITATION_REMOVED"]
        first, second = cited["citations"]
        assert first["anchor"] == {**pos, "end": 2} and first["text"] == "文"
        assert second["text"] == "原文第" and len(second["offsets"]) == 2
        assert "ref-" not in json.dumps(cited)
        lookup = await http.get(
            f"/books/{book}/read",
            params={"start": 1, "length": 1, "version_id": version},
        )
        assert lookup.json()["data"]["text"] == first["text"]
        saved = await history(root)
        assert saved[-1]["citations"] == cited["citations"]
        assert saved[-1]["citation_warnings"] == cited["citation_warnings"]
        forked = await branch(root, "cite-fork", {"turn_id": cited["turn_id"]})
        assert await history(forked["session"]["session_id"]) == saved
        from tests.app.reading.test_notebook import notebook_scenarios

        await notebook_scenarios(
            http,
            book,
            root,
            forked["session"]["session_id"],
            cited,
            pos,
            safe,
            task,
            finish,
            history,
            model,
            monkeypatch,
        )
        # Recall is computed at the queue head. A transient failure must not
        # start a second Run or lose the inherited history on retry.
        from app.reading import tasks as hooks

        recall = hooks.recall
        windows = []

        def flaky_recall(q, visible):
            windows.append([turn.turn_id for turn in visible])
            if len(windows) == 1:
                raise RuntimeError("temporary recall failure")
            return recall(q, visible)

        fork_id = (await branch(root, "memory-fork", {"turn_id": cited["turn_id"]}))[
            "session"
        ]["session_id"]
        question = {**safe, "session_id": fork_id, "question": "clarify"}
        count = len(model.requests)
        with monkeypatch.context() as patch:
            patch.setattr(hooks, "recall", flaky_recall)
            recovered = await task("recall-retry", question)
            await finish(recovered)
        assert windows == [[t["turn_id"] for t in saved]] * 2
        assert len(model.requests) == count + 1
        assert "一章" not in model.requests[-1].model_dump_json()
        restored = await history(fork_id)
        assert restored[:-1] == saved and restored[-1]["task_id"] == recovered

        # Race permanent faults against the last transaction, after output validation.
        for fault in ("missing", "changed", "revoked"):
            publishing.clear()
            proceed.clear()
            sid = (await post(sessions, "session-" + fault, source))["session_id"]
            notes = f"/books/{book}/notes"
            note = await post(notes, "note-" + fault, dict(kind="personal", body="v1"))
            q = dict(
                session_id=sid,
                version_id=version,
                note_ids=[note["id"]],
                question="fault-" + fault,
            )
            tid = await task("publish-" + fault, q)
            await asyncio.wait_for(publishing.wait(), 8)
            try:
                assert await history(sid) == []
                if fault == "revoked":
                    res = await http.delete(notes + "/" + note["id"] + "?revision=1")
                    assert res.status_code == 200
                else:
                    async with await AsyncConnection.connect(dsn) as conn:
                        sql = (
                            "DELETE FROM ai_read_app.task_notes WHERE task_id=%s"
                            if fault == "missing"
                            else """UPDATE ai_read_app.task_notes
                                SET snapshots=jsonb_set(snapshots,'{0,revision}','99')
                                WHERE task_id=%s"""
                        )
                        assert (await conn.execute(sql, (tid,))).rowcount == 1
            finally:
                proceed.set()
            assert await finish(tid, "failed") is None
            public = (await http.get("/tasks/" + tid)).json()["data"]
            assert public["error_code"] == "TASK_ACCESS_OR_INPUT_REJECTED"
            assert await history(sid) == [] and attempts.count(tid) == 1
            assert await task("publish-" + fault, q) == tid
        await finish(await task("forged", {**safe, "question": "forged"}), "failed")
        assert await history(root) == saved
