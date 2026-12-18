import os
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.modules.notes.repository import Notes, MissingNote
from app.modules.notes.units import fuse, units_for
from app.modules.notes.worker import process
from app.modules.reading.state import CompletedTurn
from app.modules.notes.units import plan_sections
from fastapi import FastAPI
import httpx
from app.gateway.routers import notes as routes
from app.gateway.routers.reading import get_reading_service


def sample():
    citations = [
        dict(
            citation_id=f"C{i}",
            book_id="b",
            ord=i,
            text="proof",
            page_start=None,
            page_end=None,
            heading_path=[],
            char_start=0,
            char_end=5,
        )
        for i in (1, 2)
    ]
    return CompletedTurn(
        turn_id=uuid4(),
        question="Why A?Why B?",
        answer="A [C1]\n\nB [C2]",
        answer_format="markdown",
        evidence_count=2,
        candidates=citations,
        citation_check=dict(citations=citations, unknown_numbers=[]),
    )


def test_units_and_fusion():
    turn = sample()
    units = units_for(uuid4(), turn)
    assert [u["citations"] for u in units] == [["C1"], ["C2"]]
    assert units[1]["question"] == "Why B?"
    assert len(units_for(uuid4(), turn.model_copy(update={"answer_format": None}))) == 1
    assert fuse({"question": ["a", "b"], "answer": ["b"]}, 2)[0] == dict(
        id="b", channels=["question", "answer"]
    )


async def test_segment_validation():
    import json

    class Model:
        async def complete(self, system, user, **kwargs):
            assert json.loads(user)["paragraphs"] == [
                {"number": 1, "text": "A"},
                {"number": 2, "text": "B"},
            ]
            return self.result

    chat = Model()
    chat.result = '{"sections":[{"question":"A","through":1},{"question":"B","through":2}]}'
    turn = sample()
    sections = await plan_sections(turn, chat)
    assert units_for(uuid4(), turn, sections)[1]["inferred"]
    chat.result = chat.result.replace('"through":2', '"through":3')
    assert len(units_for(uuid4(), turn, await plan_sections(turn, chat))) == 1


async def test_dual_route_and_degradation(monkeypatch):
    from types import SimpleNamespace
    from app.infra.vector import notes
    from app.modules.notes.search import lookup

    revision = uuid4()
    row = SimpleNamespace(state="ready", revision=revision, units=[{"id": "a"}, {"id": "b"}])

    async def embed(texts):
        return [[1.0]]

    class Client:
        def close(self):
            pass

        def search(self, collection, **params):
            assert notes.scope("reader", "book") in params["filter"]
            if params["anns_field"] == "answer":
                raise TimeoutError()
            return [
                [
                    {"id": "a", "entity": {"revision": str(revision)}},
                    {"id": "b", "entity": {"revision": "expired"}},
                    {"id": "foreign", "entity": {"revision": str(revision)}},
                ]
            ]

    monkeypatch.setattr(notes, "connect", Client)
    monkeypatch.setattr(notes, "embed", embed)
    hits, failed = await lookup("reader", "book", [row], "query")
    assert hits == [{"id": "a", "channels": ["question"]}]
    assert failed == ["answer"]


def test_metrics():
    from evals.reading.evaluate_notes import evaluate

    def reply(request):
        assert request.url.params["mode"] in ("question", "answer", "both")
        data = dict(
            failed=[],
            notes=[dict(state="ready", units=[dict(id="a"), dict(id="b")])],
            hits=[dict(id="b"), dict(id="a")],
        )
        return httpx.Response(200, json={"data": data})

    cases = [dict(query="synonym", expected=["a"]), dict(query="unrelated", expected=[])]
    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        result = evaluate(client, "http://test/notes", cases, 2)
    assert result["both"]["first_ranks"] == [2]
    assert result["answer"]["recall_at_k"] == 1
    assert result["question"]["negative_hit_rate"] == 1


async def test_persistence(monkeypatch):
    url = os.getenv("TEST_NOTES_POSTGRES_URL")
    if not url:
        pytest.skip("Requires isolated PostgreSQL with migrations 000–013")
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine)
    book = uuid4().hex
    store = Notes("u", book, sessions)
    async with sessions.begin() as db:
        await db.execute(
            text("""INSERT INTO books(id,user_id,title,file_name,file_size,file_sha256,file_mime)
                                VALUES(:id,'u','a','a',1,'a','a')"""),
            {"id": book},
        )
    try:
        source, turn = uuid4(), sample()
        key = await store.save(source, turn)
        assert await store.save(source, turn) == key
        assert not await Notes("other", book, sessions).read()
        with pytest.raises(MissingNote):
            await Notes("other", book, sessions).change(key)
        async with sessions() as db:
            assert (
                await db.scalar(
                    text("SELECT count(*) FROM reading_note_sources WHERE note_id=:key"), {"key": key}
                )
                == 4
            )

        async def write(client, row, units):
            assert len(units) == 2
            if not client:
                raise TimeoutError()

        monkeypatch.setattr("app.infra.vector.notes.write", write)
        await process(None, sessions)
        assert (await store.read())[0].state == "failed"
        await store.rebuild()

        class Client:
            def delete(self, *args, **kwargs):
                pass

        await process(Client(), sessions)
        assert (await store.read())[0].state == "ready"
        api = FastAPI()
        api.include_router(routes.router)

        class Service:
            async def note_source(self, *args):
                return source, turn

            async def note_version(self, *args):
                return None

        api.dependency_overrides[get_reading_service] = Service
        monkeypatch.setattr(routes, "Notes", lambda user, book: Notes(user, book, sessions))
        base = f"/api/v1/books/{book}/notes"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api), base_url="http://test", headers={"X-User-Id": "u"}
        ) as http:
            saved = await http.post(base, json={"session_id": str(source), "turn_id": str(turn.turn_id)})
            assert saved.json()["data"] == str(key)
            listed = (await http.get(base)).json()["data"]
            assert listed["notes"][0]["turn"]["citations"][0]["location"] == "unavailable"
            draft = await http.post(base + "/draft", json={"topics": {str(key): "Topic"}})
            assert len(draft.json()["data"][0]["items"]) == 2
        await store.change(key, "comment")
        chapters = [dict(items=[dict(note_id=str(key))])]
        assert await store.draft(chapters, {key: "comment"}) == chapters
        await store.change(key)
        assert not await store.read()
        assert not await store.draft()
        await process(Client(), sessions)
    finally:
        async with sessions.begin() as db:
            await db.execute(text("DELETE FROM books WHERE id=:id"), {"id": book})
        await engine.dispose()
