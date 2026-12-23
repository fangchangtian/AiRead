"""Shared integration scenarios run inside test_sessions' isolated database."""

import asyncio
import json
from types import SimpleNamespace
import pytest
from app.reading.memory.retrieval import recall
from app.notes.projection import project
from app.notes.models import Invalid
from app.notes.search import search


def test_history_scope_before_ranking():
    def turn(i, end=10, version="v"):
        return SimpleNamespace(
            version_id=version,
            readable_end=end,
            question="自由" if i < 7 else "猫",
            answer=str(i),
        )

    recent, older = recall(
        turn(0),
        [
            turn(0, None),
            turn(1, 11),
            turn(2, 1, "other"),
            *[turn(i) for i in range(3, 15)],
        ],
    )
    assert len(recent) == 8
    assert {t.answer for t in older} == {"3", "4", "5", "6"}


def test_memory_soft_quota():
    from ai_read_harness.context.contracts import ContextCandidate
    from ai_read_harness.context.budget import ContextBudget
    from ai_read_harness.models import InputTokenCount
    from app.reading.agent.context import ReadingSelector, ReadingRanker

    items = tuple(
        ContextCandidate(str(i), "reference", name, i, cost)
        for i, (name, cost) in enumerate(
            [("memory:0", 2400), ("memory:1", 1200), ("near:0", 900)]
        )
    )

    def select(window):
        return (
            ReadingSelector()
            .select(
                items,
                {str(i): None for i in range(3)},
                ReadingRanker(),
                ContextBudget(window, 1, None),
                lambda rows: InputTokenCount(
                    tokens=1 + sum(c.payload for c in rows), precision="exact"
                ),
            )
            .selected
        )

    assert select(3700) == (items[0], items[2])
    assert select(5000) == items


def test_projection():
    q = dict(reading_scope="UP_TO_POSITION", position=dict(start=4), version_id="v")
    note = dict(
        title="",
        tags=[],
        body="",
        comment="",
        kind="excerpt",
        source=dict(
            anchor=dict(end=4, version_id="v"), text="visible", headings=["hidden"]
        ),
    )
    assert "hidden" not in project(note, q)
    for field, value in (
        ("comment", "future"),
        ("title", "unsafe"),
        ("tags", ["spoiler"]),
    ):
        with pytest.raises(Invalid):
            project(note | {field: value}, q)
    with pytest.raises(Invalid):
        project(note, q | dict(position=dict(start=3)))


@pytest.mark.parametrize(
    "field",
    ["title", "tags", "comment", "body", "question", "answer", "excerpt", "citation"],
)
def test_matching(field):
    source = dict(
        question="问题", answer="回答", text="摘录", citations=[dict(text="引用")]
    )
    note = dict(title="标题", tags=["专题"], comment="评论", body="正文", source=source)
    query = dict(
        title="标题",
        tags="专题",
        comment="评论",
        body="正文",
        question="问题",
        answer="回答",
        excerpt="摘录",
        citation="引用",
    )[field]
    assert search([dict(content=note)], query, field, None, "专题")[0][
        "matched_fields"
    ] == [field]


async def notebook_scenarios(
    http, book, root, child, cited, pos, safe, task, finish, history, model, monkeypatch
):
    base = f"/books/{book}"
    notes = base + "/notes"
    drafts = base + "/drafts"

    async def send(method, path, body=None, status=200, **kwargs):
        res = await http.request(method, path, json=body, **kwargs)
        assert res.status_code == status, res.text
        return res.json()["data"]

    saved = await send(
        "POST", notes, dict(kind="turn", session_id=child, turn_id=cited["turn_id"])
    )
    assert saved["content"]["source"]["citations"] == cited["citations"]
    assert saved["content"]["session_id"] == root
    duplicate = await send(
        "POST", notes, dict(kind="turn", session_id=root, turn_id=cited["turn_id"])
    )
    assert saved == duplicate
    anchor = pos | dict(end=2)
    excerpt = await send("POST", notes, dict(kind="excerpt", anchor=anchor))
    assert excerpt == await send("POST", notes, dict(kind="excerpt", anchor=anchor))
    assert excerpt["content"]["source"]["text"] == "文"
    note = await send(
        "POST", notes, dict(kind="personal", body="个人见解XYZ", tags=["自由"])
    )
    key = note["id"]
    path = notes + "/" + key
    await send("GET", path, status=404, headers={"X-User-Id": "bob"})
    assert (await send("GET", notes, params=dict(field="body", q="见解", tag="自由")))[
        "total"
    ] == 1
    chapters = [
        dict(
            title="第一章",
            blocks=[
                dict(kind="text", text="开头"),
                dict(kind="note", note_id=key),
                dict(kind="note", note_id=saved["id"]),
            ],
        )
    ]
    data = dict(title="读后感", chapters=chapters)
    draft = await send("POST", drafts, data)
    url = drafts + "/" + draft["id"]
    await send("PATCH", path, dict(body="新版", revision=1))
    await send("PATCH", path, dict(body="冲突", revision=1), 409)

    async def block():
        return (await send("GET", url))["content"]["chapters"][0]["blocks"][1]

    item = await block()
    assert item["status"] == "updated"
    exported = await http.get(url + "/markdown")
    assert (
        "个人见解XYZ" in exported.text
        and "新版" not in exported.text
        and "开头" in exported.text
    )
    chapters[0]["blocks"][1].update(block_id=item["block_id"], sync=True)
    await send("PUT", url + "?revision=1", data)
    assert (await block())["snapshot"]["body"] == "新版"
    await send("DELETE", path + "?revision=2")
    assert (await block())["status"] == "deleted"
    assert (await send("GET", notes + "?deleted=true"))["total"] == 1
    await send("POST", path + "/restore?revision=3")
    await send("DELETE", url + "?revision=2")
    await send("POST", url + "/restore?revision=3")
    q = safe | dict(question="clarify", session_id=child, note_ids=[key])
    await send(
        "POST",
        "/tasks",
        dict(task_type="reading.ask", input=q),
        422,
        headers={"Idempotency-Key": "unsafe-note"},
    )
    q["note_ids"] = [excerpt["id"], saved["id"]]
    tid = await task("selected", q)
    await send(
        "PATCH", notes + "/" + excerpt["id"], dict(revision=1, comment="不应出现在请求")
    )
    assert await task("selected", q) == tid
    await finish(tid)
    refs = json.loads(model.requests[-1].messages[-1].content)["references"]
    selected = [r for r in refs if r.get("title") == "个人笔记"]
    assert len(selected) == 2 and all("citation_id" not in r for r in selected)
    assert "不应出现在请求" not in str(selected)
    turns = await history(child)
    assert turns[-1]["note_revisions"] == {excerpt["id"]: 1, saved["id"]: 1}
    large = await send("POST", notes, dict(kind="personal", body="x" * 7000))
    count = len(model.requests)
    await finish(
        await task(
            "large-note", q | dict(reading_scope="FULL_BOOK", note_ids=[large["id"]])
        ),
        "stopped",
    )
    assert await history(child) == turns and len(model.requests) == count
    # Make the original question older than the recent dialogue window.
    plain = q | dict(note_ids=[])
    for i in range(8):
        await finish(await task(f"recent-{i}", plain))
    await finish(await task("recall", plain))
    refs = json.loads(model.requests[-1].messages[-1].content)["references"]
    assert any(
        r.get("title") == "相关历史问答"
        and "clarify" in r["text"]
        and "citation_id" not in r
        for r in refs
    )

    # Remove a note after its admission transaction but before queue-head preparation.
    from app.infrastructure.postgres.notes import PostgresNotes

    waiting, release = asyncio.Event(), asyncio.Event()
    original = PostgresNotes.frozen

    async def paused(store, *args):
        waiting.set()
        await release.wait()
        return await original(store, *args)

    monkeypatch.setattr(PostgresNotes, "frozen", paused)
    count = len(model.requests)
    tid = await task(
        "delete-in-queue", plain | dict(note_ids=[key], reading_scope="FULL_BOOK")
    )
    await asyncio.wait_for(waiting.wait(), 5)
    try:
        await send("DELETE", path + "?revision=4")
    finally:
        release.set()
    await finish(tid, "failed")
    assert (await send("GET", "/tasks/" + tid))[
        "error_code"
    ] == "TASK_ACCESS_OR_INPUT_REJECTED"
    assert len(model.requests) == count
