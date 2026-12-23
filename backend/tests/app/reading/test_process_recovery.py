"""Recover a completed reading graph before Run completion and business publication."""

import asyncio
import json
import os
from unittest.mock import patch

import psycopg
import pytest

from app.bootstrap.api import create_app
from app.config import Settings
from app.reading.workflow import ReadingWorkflow
from tests.app.reading.test_agent import Model
from tests.app.tasks.test_process_recovery import (
    initialize,
    instance,
    run_server,
    snapshot,
    wait,
)


def serve(directory, stage):
    dsn = os.environ["TEST_READING_RECOVERY_POSTGRES_URL"]

    class CitingModel(Model):
        async def invoke(self, request, **kwargs):
            with (directory.parent / "calls").open("a", encoding="utf8") as log:
                log.write(request.messages[-1].role + "\n")
            result = await super().invoke(request, **kwargs)
            if request.messages[-1].role != "tool":
                return result
            ref = json.loads(request.messages[-2].content)["output"]["citation_id"]
            message = result.message.model_copy(
                update={"content": f"[[quote:{ref}|原文]]"}
            )
            return result.model_copy(update={"message": message})

    original = ReadingWorkflow.run

    async def pause(self, input, *, context):
        result = await original(self, input, context=context)
        if stage == "completed":
            (directory / "paused").touch()
            await asyncio.Event().wait()
        return result

    app = create_app(
        Settings(
            _env_file=None,
            app_database_url=dsn,
            app_dev_auth=True,
            app_books_enabled=True,
        ),
        reading_model=(CitingModel(), "offline"),
    )
    with patch.object(ReadingWorkflow, "run", pause):
        run_server(app, directory)


def test_reading_process_recovery(tmp_path):
    dsn = os.getenv("TEST_READING_RECOVERY_POSTGRES_URL")
    if not dsn:
        pytest.skip("Requires a disposable empty reading recovery database")
    with psycopg.connect(dsn, autocommit=True) as db:
        assert not db.execute(
            "SELECT 1 FROM pg_namespace WHERE nspname IN ('harness','ai_read_app')"
        ).fetchall()
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            runner.run(initialize(dsn))
        exercise(db, tmp_path)


def exercise(db, root):
    def post(url, key, data):
        res = client.post(url, headers={"Idempotency-Key": key}, json=data)
        assert res.is_success, res.text
        return res.json()["data"]

    with instance(root, "completed", target=serve) as client:
        book = client.post(
            "/books", files={"file": ("book.txt", "原文与注释".encode(), "text/plain")}
        ).json()["data"]["book_id"]
        source = {"book_id": book}
        ingest = post("/tasks", "ingest", dict(task_type="books.ingest", input=source))
        url = "/tasks/" + ingest["task_id"]
        wait(lambda: snapshot(client, url)["status"] == "succeeded")
        version = snapshot(client, url)["result"]["version_id"]
        session = post("/reading/sessions", "s", source)["session_id"]
        base = "/reading/sessions/" + session
        notes = f"/books/{book}/notes"
        key = post(notes, "n", dict(kind="personal", body="初版"))["id"]
        question = dict(
            session_id=session, version_id=version, question="引用原文", note_ids=[key]
        )
        data = dict(task_type="reading.ask", input=question)
        task = post("/tasks", "ask", data)["task_id"]
        path = "/tasks/" + task
        wait((root / "completed/paused").exists)
        assert snapshot(client, path)["result"] is None
        assert snapshot(client, base + "/history") == []
        assert client.patch(
            notes + "/" + key, json=dict(revision=1, body="修订")
        ).is_success

    with instance(root, "restart", target=serve, crash=False) as client:
        assert post("/tasks", "ask", data)["task_id"] == task
        wait(lambda: snapshot(client, path)["status"] in ("succeeded", "failed"), 70)
        saved = snapshot(client, path)
        assert saved["status"] == "succeeded", saved
        result = saved["result"]
        assert result["answer"] == "“原文”[1]"
        assert result["citations"][0]["text"] == "原文"
        [turn] = snapshot(client, base + "/history")
        assert turn["note_revisions"] == {key: 1}
        assert turn["task_id"] == task and turn["citations"] == result["citations"]
        fork = post(base + "/branches", "fork", dict(turn_id=turn["turn_id"]))
        note = post(
            notes,
            "save",
            dict(
                kind="turn",
                session_id=fork["session"]["session_id"],
                turn_id=turn["turn_id"],
            ),
        )
        assert note["content"]["source"]["citations"] == result["citations"]
        assert post("/tasks", "ask", data)["task_id"] == task
        assert snapshot(client, path) == saved
        assert db.execute(
            """SELECT outcome FROM harness.run_attempts JOIN ai_read_app.tasks USING(run_id)
               WHERE task_id=%s ORDER BY attempt""",
            (task,),
        ).fetchall() == [("ownership_lost",), ("finished",)]
    assert (root / "calls").read_text().splitlines() == ["user", "tool"]
