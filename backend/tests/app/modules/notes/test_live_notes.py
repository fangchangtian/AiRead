"""Opt-in live smoke test with synthetic reader data and disposable storage."""

import os
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.settings import settings
from app.infra.llm.deepseek import DeepSeekReadingChat
from app.infra.vector import notes
from app.modules.notes.repository import Notes
from app.modules.notes.search import lookup
from app.modules.notes.worker import process
from app.modules.reading.state import CompletedTurn


def example():
    passages = ["师者，所以传道受业解惑也。", "无贵无贱，无长无少，道之所存，师之所存也。"]
    citations = [
        dict(
            citation_id=f"C{i}",
            book_id="essay",
            ord=i - 1,
            text=passage,
            heading_path=["师说"],
            char_start=0,
            char_end=len(passage),
            page_start=None,
            page_end=None,
        )
        for i, passage in enumerate(passages, 1)
    ]
    return CompletedTurn(
        turn_id=uuid4(),
        question="老师的职责有哪些？选择老师应看重什么？",
        answer="老师负责传道、授业、解惑。 [C1]\n\n择师以是否掌握道理为准，不受年龄和社会地位限制。 [C2]",
        answer_format="markdown",
        candidates=citations,
        evidence_count=2,
        citation_check=dict(citations=citations, unknown_numbers=[]),
    )


@pytest.mark.skipif(os.getenv("RUN_LIVE_NOTES") != "1", reason="requires live model, PostgreSQL and Milvus")
async def test_live_notes(monkeypatch):
    namespace = "notes_test_" + uuid4().hex
    monkeypatch.setattr(notes, "COLLECTION", namespace)
    client = notes.connect()
    engine = create_async_engine(
        settings.db.url, connect_args={"server_settings": {"search_path": namespace}}
    )
    sessions = async_sessionmaker(engine)
    store = Notes("reader", "essay", sessions)
    migration = Path(__file__).resolve().parents[4] / "migrations/013_reading_notes.sql"
    try:
        async with engine.begin() as db:
            await db.execute(text(f'CREATE SCHEMA "{namespace}"'))
            await db.execute(text("CREATE TABLE books (id text PRIMARY KEY)"))
            await db.execute(text("INSERT INTO books VALUES ('essay')"))
            sql = migration.read_text(encoding="utf-8").strip().removeprefix("BEGIN;").removesuffix("COMMIT;")
            await (await db.get_raw_connection()).driver_connection.execute(sql)
        notes.initialize(client)
        print("collection ready", client.list_indexes(namespace))
        async with httpx.AsyncClient() as http:
            key = await store.save(uuid4(), example(), DeepSeekReadingChat(http, settings.llm))
        rows = await store.read()
        units = rows[0].units
        print("split", len(units), [unit["citations"] for unit in units])
        assert [unit["citations"] for unit in units] == [["C1"], ["C2"]]
        await process(client, sessions)
        rows = await store.read()
        assert rows[0].state == "ready", rows[0].failure
        for mode, query, index in [
            ("question", "教师承担什么任务？", 0),
            ("answer", "年龄和社会地位", 1),
            ("both", "择师的标准是什么？", 1),
        ]:
            hits, failed = await lookup("reader", "essay", rows, query, mode, limit=2, restrict=True)
            print(mode, [hit["channels"] for hit in hits], failed)
            assert not failed and hits and hits[0]["id"] == units[index]["id"]
        assert await lookup("other", "essay", rows, "择师") == ([], [])
        await store.rebuild()
        await process(client, sessions)
        refreshed = await store.read()
        assert refreshed[0].state == "ready" and refreshed[0].revision != rows[0].revision
        hits, failed = await lookup("reader", "essay", refreshed, "教师的职责")
        assert hits and not failed
        await store.change(key)
        await process(client, sessions)
        assert not client.query(namespace, filter="", output_fields=["count(*)"], consistency_level="Strong")[
            0
        ]["count(*)"]
    finally:
        try:
            if client.has_collection(namespace):
                client.drop_collection(namespace)
        finally:
            client.close()
            async with engine.begin() as db:
                await db.execute(text(f'DROP SCHEMA IF EXISTS "{namespace}" CASCADE'))
            await engine.dispose()
