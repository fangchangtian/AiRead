import asyncio
import json
import os
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.conninfo import make_conninfo
from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from ai_read_harness.models import FinishReason, InputTokenCount, ModelCapabilities, ModelMessage, ModelResponse
from ai_read_harness.runtime.runner import RunRunner
from app.bootstrap.reading import bind_reading_callbacks
from app.bootstrap.run_worker import build_reading_worker
from app.core.settings import APP_ROOT, settings
from app.gateway.dependencies import get_book_service
from app.gateway.http import install_api
from app.gateway.routers.books import router as books_router
from app.gateway.routers.reading import router as reading_router
from app.gateway.routers.runs import router as runs_router

from app.infra.queue.memory import InMemoryIngestQueue
from app.infra.storage.memory import InMemoryObjectStorage
from app.modules.books.exceptions import BookNotReady
from app.modules.books.models import Book, BookChunk, BookJob
from app.modules.books.repository import BookRepository
from app.modules.books.service import BookService
from app.modules.reading.citations import EvidenceTable, resolve_citation
from app.modules.reading.contracts import AnswerDraft
from app.modules.reading.memory.repository import PostgresReadingMemoryRepository, ReadingMemoryRecord
from app.modules.reading.repository import ReadingSession
from app.modules.reading.service import (
    ReadingBranchConflict, ReadingForkTurnNotFound, ReadingService, ReadingSessionBusy,
    ReadingSessionNotFound, ReadingTurnConflict,
)
from app.modules.reading.state import CompletedTurn, ReadingCheckpoints, ReadingStateUnavailable, ReadingStateWriteFailed
from app.modules.reading.retrieval import HybridSearchResult, RankedEvidence
from app.modules.runs.repository import RunRepository
from app.infra.retrieval.vector import ChunkIndexMismatch, RetrievedChunk


def search_result(version, book_id="book01"):
    chunks = (
        RetrievedChunk(book_id, 0, 1.0, "单页", (), 1, 1, 0, 2),
        RetrievedChunk(book_id, 1, 1.0, "跨页", (), 2, 3, 3, 5),
        RetrievedChunk(book_id, 2, 1.0, "无页码", ("第一章",), None, None, 6, 9),
    )
    return HybridSearchResult(
        book_id, version, tuple(RankedEvidence(c, 1, None, 1.0) for c in chunks), (), "disabled", None,
    )


def test_citations_scope_and_location():
    version = datetime.now(timezone.utc), "job"
    result = search_result(version)
    table = EvidenceTable.from_result(result, result.book_id)
    checked = table.validate(table.id, ("C2", "wrong", "C1", "C2", "C3"))
    assert checked.unknown_numbers == ("wrong",)
    assert [c.citation_id for c in checked.citations] == ["C2", "C1", "C3"]
    assert [(c.page_start, c.page_end) for c in checked.citations] == [(2, 3), (1, 1), (None, None)]
    assert [resolve_citation(c, version).location for c in checked.citations] == [
        "page", "page", "passage",
    ]
    assert resolve_citation(checked.citations[0], (version[0], "next")).location == "stale"
    assert resolve_citation(checked.citations[0], None).location == "unavailable"
    new_table = EvidenceTable.from_result(result, result.book_id)
    with pytest.raises(ValueError, match="different evidence table"):
        new_table.validate(table.id, ("C1",))
    with pytest.raises(ChunkIndexMismatch):
        EvidenceTable.from_result(result, "another_book")
    with pytest.raises(ChunkIndexMismatch):
        EvidenceTable.from_result(replace(result, evidence=result.evidence * 2), result.book_id)
    empty = EvidenceTable.from_result(replace(result, evidence=()), result.book_id)
    assert empty.validate(empty.id, ("C1",)).citations == ()


@pytest.mark.asyncio
async def test_checkpoint_only_publishes_complete_turns():
    session_id = uuid4()
    saver = InMemorySaver()
    checkpoints = ReadingCheckpoints(saver)
    assert await checkpoints.read(session_id) == ()
    result = search_result((datetime.now(timezone.utc), "job"))
    evidence = EvidenceTable.from_result(result, result.book_id)
    turn = CompletedTurn(
        turn_id=uuid4(), question="问题", answer="解释",
        citation_check=evidence.validate(evidence.id, ("C1",)), evidence_count=3,
    )
    await checkpoints.save(session_id, (turn,))
    pinned = await checkpoints.load(session_id)
    second = turn.model_copy(update={"turn_id": uuid4()})
    await checkpoints.save(session_id, (turn, second))
    assert (await ReadingCheckpoints(saver).load(session_id, pinned.checkpoint_id)).turns == (turn,)
    with pytest.raises(ReadingStateUnavailable):
        await checkpoints.load(uuid4(), pinned.checkpoint_id)
    with pytest.raises(ReadingStateUnavailable):
        await checkpoints.load(session_id, "missing")
    await checkpoints.save(session_id, (turn,))
    assert await ReadingCheckpoints(saver).read(session_id) == (turn,)
    assert await checkpoints.read(uuid4()) == ()


@pytest.mark.asyncio
async def test_postgres_reading_lifecycle(monkeypatch):
    url = os.environ.get("TEST_READING_POSTGRES_URL")
    if not url:
        pytest.skip("set TEST_READING_POSTGRES_URL to a writable PostgreSQL test database")
    schema = f"reading_test_{uuid4().hex}"
    parsed = make_url(url)
    options = f"-c search_path={schema},public"
    engine = create_async_engine(url)
    scoped = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    locks = create_async_engine(url, pool_size=2, max_overflow=0)
    conninfo = make_conninfo(
        host=parsed.host or "localhost", port=parsed.port or 5432,
        dbname=parsed.database, user=parsed.username, password=parsed.password, options=options,
    )
    sessions = async_sessionmaker(scoped, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f"CREATE SCHEMA {schema}"))
        async with scoped.begin() as conn:
            await conn.run_sync(Book.__table__.create)
            await conn.run_sync(BookJob.__table__.create)
            await conn.run_sync(BookChunk.__table__.create)
            migrations = APP_ROOT / "migrations"
            for name in ("007_reading_sessions.sql", "008_agent_runs.sql"):
                statements = (migrations / name).read_text(encoding="utf-8").replace("public.", "").split(";")
                for statement in statements:
                    if statement.strip() not in {"", "BEGIN", "COMMIT"}:
                        await conn.execute(text(statement))
            await conn.execute(insert(Book), [
                dict(id=book, user_id="reader", status="ready", title=book, file_name="test.pdf",
                     file_size=1, file_sha256="a" * 64, file_mime="application/pdf")
                for book in ("book01", "book02")
            ])
            legacy_session = uuid4()
            await conn.execute(text("INSERT INTO reading_sessions (id, user_id, book_id) VALUES (:id, 'reader', 'book01')"),
                               {"id": legacy_session})
            branch_sql = (migrations / "011_reading_session_branches.sql").read_text(encoding="utf-8").strip()
            raw = await conn.get_raw_connection()
            await raw.driver_connection.execute(branch_sql.removeprefix("BEGIN;").removesuffix("COMMIT;").replace("public.", ""))
            management_sql = (migrations / "012_reading_session_management.sql").read_text(encoding="utf-8")
            await conn.execute(text(management_sql.replace("public.", "")))
            assert (await conn.execute(text("SELECT fork_turn_id, title, archived_at FROM reading_sessions WHERE id = :id"),
                                       {"id": legacy_session})).one() == (None, None, None)
            await conn.execute(text("DELETE FROM reading_sessions WHERE id = :id"), {"id": legacy_session})
            await conn.execute(insert(BookChunk), [
                dict(book_id="book01", ord=order, text=value, heading_path=[], page_start=page,
                     page_end=page, char_start=order, char_end=order + len(value),
                     page_spans=[], strategy_version="fixture")
                for order, (value, page) in enumerate((("单页", 1), ("页跨页", 2)))
            ])

        passage = "单页"

        async def hybrid_search(user, book, query):
            async with sessions() as db:
                version = await BookRepository(db).get_ready_index_version(book, user)
            assert version is not None
            result = search_result(version, book)
            first_hit, *other_hits = result.evidence
            first_hit = replace(first_hit, chunk=replace(first_hit.chunk, text=passage))
            return replace(result, evidence=(first_hit, *other_hits))

        retrieve = AsyncMock(side_effect=hybrid_search)

        async def set_book_status(status, book_id="book01"):
            async with scoped.begin() as conn:
                await conn.execute(update(Book).where(Book.id == book_id).values(
                    status=status, updated_at=datetime.now(timezone.utc),
                ))

        def service(saver, *, memory_maintenance_enabled=False):
            return ReadingService(
                sessions, locks, ReadingCheckpoints(saver), storage=InMemoryObjectStorage(),
                queue=InMemoryIngestQueue(), retrieve=retrieve, memory_maintenance_enabled=memory_maintenance_enabled,
            )

        async def memory_record(session_id):
            async with sessions() as db:
                return await db.get(ReadingMemoryRecord, session_id)

        async def answer(question, history, evidence):
            return AnswerDraft(evidence.id, f"解释 {len(history) + 1}", ("C1", "C2", "C3"))

        async with AsyncPostgresSaver.from_conn_string(conninfo) as saver:
            await saver.setup()
            reading = service(saver)
            first = await reading.create_session("reader", "book01")
            other = await reading.create_session("reader", "book02")
            with pytest.raises(ReadingSessionNotFound):
                await reading.read_history("someone", first.id)

            completed_id = uuid4()
            graph = reading._checkpoints._graph
            save_state = graph.aupdate_state

            async def fail_before_write(*args, **kwargs):
                raise ConnectionError("checkpoint write did not start")

            with monkeypatch.context() as fault:
                fault.setattr(graph, "aupdate_state", fail_before_write)
                with pytest.raises(ReadingStateWriteFailed):
                    await reading.run_turn("reader", first.id, completed_id, "第一问", generate=answer)
            assert await reading.read_history("reader", first.id) == ()

            async def lose_ack_after_commit(*args, **kwargs):
                await save_state(*args, **kwargs)
                raise ConnectionError("checkpoint response lost")

            with monkeypatch.context() as fault:
                fault.setattr(graph, "aupdate_state", lose_ack_after_commit)
                with pytest.raises(ReadingStateWriteFailed):
                    await reading.run_turn("reader", first.id, completed_id, "第一问", generate=answer)

            async def unexpected(*args):
                pytest.fail("a completed turn must not call generation again")

            replay = await reading.run_turn(
                "reader", first.id, completed_id, "第一问", generate=unexpected,
            )
            assert replay.completed.turn_id == completed_id

            app = FastAPI()
            install_api(app)
            app.include_router(books_router)
            app.include_router(reading_router)
            app.include_router(runs_router)
            app.state.reading_service = reading
            monkeypatch.setattr(settings.retrieval, "qa_enabled", True)
            responses = []

            async def position_chat(system, user, *, stage, **options):
                if stage == "rewrite":
                    return "原文"
                payload = json.loads(user)
                responses.append((system, payload))
                has_following = any(ref.get("relation") == "following_passage" for ref in payload["evidence"])
                citation = "C2" if has_following else "C1"
                return json.dumps({"status": "answered", "paragraphs": [{"text": "解释", "citation_ids": [citation]}]})

            model = SimpleNamespace(complete=AsyncMock(side_effect=position_chat))
            run_repo = RunRepository(sessions)
            app.state.reading_chat = model
            app.state.run_repository = run_repo
            app.state.run_config_version = "v1"

            async def book_service():
                async with sessions() as db:
                    yield BookService(db, storage=InMemoryObjectStorage(), queue=InMemoryIngestQueue())

            app.dependency_overrides[get_book_service] = book_service
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test",
                headers={"X-User-Id": "reader"},
            ) as client:
                shelf = (await client.get("/api/v1/books", params={"limit": 1})).json()["data"]
                assert len(shelf["items"]) == 1 and shelf["next_offset"] == 1
                listed = (await client.get("/api/v1/books/book01/reading-sessions")).json()["data"]
                assert [session["session_id"] for session in listed["items"]] == [str(first.id)]
                session_path = f"/api/v1/reading-sessions/{first.id}"
                assert (await client.get(session_path)).json()["data"]["book_id"] == "book01"
                document_path = "/api/v1/books/book01/document"
                document = await client.get(document_path, params={"limit": 1})
                assert document.headers["cache-control"] == "private, no-store"
                page = document.json()["data"]
                assert page["chunks"][0]["text"] == "单页" and page["next_start"] == 1
                history = (await client.get(session_path + "/turns")).json()["data"]
                assert history[0]["citations"][0]["document_revision"] == page["document_revision"]
                other_user = {"X-User-Id": "someone"}
                assert (await client.get(document_path, headers=other_user)).status_code == 404
                assert (await client.get(session_path, headers=other_user)).status_code == 404
                assert (await client.get("/api/v1/books", headers=other_user)).json()["data"]["items"] == []

                list_path = "/api/v1/books/book01/reading-sessions"
                assert (await client.patch(session_path, json={"title": "   "})).status_code == 422
                assert (await client.patch(session_path, json={"archived": True}, headers=other_user)).status_code == 404
                renamed = await client.patch(session_path, json={"title": "  原文笔记  "})
                assert renamed.json()["data"]["title"] == "原文笔记"
                archived = (await client.patch(session_path, json={"archived": True})).json()["data"]
                assert archived["title"] == "原文笔记" and archived["archived_at"]
                assert (await client.patch(session_path, json={"archived": True})).json()["data"] == archived
                assert (await client.get(list_path)).json()["data"]["items"] == []
                assert (await client.get(list_path, params={"archived": "true"})).json()["data"]["items"] == [archived]
                assert (await client.get(session_path + "/turns")).json()["data"] == history
                restored = (await client.patch(session_path, json={"archived": False})).json()["data"]
                assert restored["archived_at"] is None and restored["title"] == "原文笔记"
                assert (await client.get(list_path)).json()["data"]["items"] == [restored]

                reader = await reading.create_session("reader", "book01")
                anchor = {"book_id": "book01", "document_revision": page["document_revision"], "ord": 0}
                anchored = {"turn_id": str(uuid4()), "question": "下一段讲了什么？", "reading_anchor": anchor}
                turn_path = f"/api/v1/reading-sessions/{reader.id}/turns"
                hybrid_calls = retrieve.await_count
                direct = await client.post(turn_path, json=anchored)
                assert direct.status_code == 200
                assert direct.json()["data"]["citations"][0]["text"] == "页跨页"
                assert responses[-1][1]["evidence"] == [
                    {"id": "C1", "text": "单页", "relation": "selected_passage"},
                    {"id": "C2", "text": "页跨页", "relation": "following_passage", "overlap_chars": 1},
                ]
                replay = await client.post(turn_path, json=anchored)
                assert replay.json()["data"] == direct.json()["data"] and len(responses) == 1
                changed = await client.post(turn_path, json=anchored | {"reading_anchor": anchor | {"ord": 1}})
                assert changed.status_code == 409

                job = anchored | {"session_id": str(reader.id), "turn_id": str(uuid4())}
                run_headers = {"Idempotency-Key": "read-position"}
                queued = await client.post("/api/v1/runs", json=job, headers=run_headers)
                assert queued.status_code == 202
                run_id = queued.json()["data"]["run_id"]
                assert (await client.post("/api/v1/runs", json=job, headers=run_headers)).status_code == 200
                runtime = SimpleNamespace(chat=model, reading=reading, runs=run_repo, runner=RunRunner(), config_version="v1")
                assert await build_reading_worker(runtime).run_one()
                result = (await client.get(f"/api/v1/runs/{run_id}")).json()["data"]
                assert result["status"] == "completed"
                assert result["result"]["citations"] == direct.json()["data"]["citations"]
                assert responses[1][1]["evidence"] == responses[0][1]["evidence"]
                last_anchor = anchored | {"turn_id": str(uuid4()), "reading_anchor": anchor | {"ord": 1}}
                assert (await client.post(turn_path, json=last_anchor)).status_code == 200
                assert responses[-1][1]["evidence"] == [
                    {"id": "C1", "text": "页跨页", "relation": "selected_passage"},
                ]
                assert retrieve.await_count == hybrid_calls

                for invalid in ({"book_id": "book02"}, {"document_revision": "0" * 64}, {"ord": 200}):
                    fallback_input = anchored | {"turn_id": str(uuid4()), "reading_anchor": anchor | invalid}
                    fallback = await client.post(turn_path, json=fallback_input)
                    assert fallback.status_code == 200
                    system, payload = responses[-1]
                    assert "无法核验" in system
                    assert payload["evidence"][0] == {"id": "C1", "text": "单页"}
                assert retrieve.await_count == hybrid_calls + 3

            with pytest.raises(ReadingTurnConflict):
                await reading.run_turn("reader", first.id, completed_id, "不同", generate=unexpected)

            generation_started = asyncio.Event()
            release_generation = asyncio.Event()

            async def pause(*args):
                generation_started.set()
                await release_generation.wait()
                return await answer(*args)

            cancelled = asyncio.create_task(
                reading.run_turn("reader", first.id, uuid4(), "取消", generate=pause)
            )
            await asyncio.wait_for(generation_started.wait(), 5)
            with pytest.raises(ReadingSessionBusy):
                await reading.run_turn("reader", first.id, uuid4(), "并发", generate=unexpected)
            await reading.run_turn("reader", other.id, uuid4(), "独立会话", generate=answer)
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
            assert len(await reading.read_history("reader", first.id)) == 1

            async def reimport_during_generation(*args):
                await set_book_status("parsing")
                return await answer(*args)

            next_id = uuid4()
            with pytest.raises(BookNotReady):
                await reading.run_turn(
                    "reader", first.id, next_id, "追问", generate=reimport_during_generation,
                )
            during = await reading.read_history("reader", first.id)
            assert len(during) == 1
            assert during[0].citations[0].location == "unavailable"
            assert during[0].citations[0].citation.text == "单页"
            replay = await reading.run_turn(
                "reader", first.id, completed_id, "第一问", generate=unexpected,
            )
            assert replay.citations[0].location == "unavailable"

            await set_book_status("ready")
            passage = "新版"
            second = await reading.run_turn("reader", first.id, next_id, "追问", generate=answer)
            assert second.completed.answer == "解释 2"

            # Apply the upgrade after pre-Memory reading history already exists.
            memory_sql = APP_ROOT / "migrations" / "010_reading_memory.sql"
            for _ in range(2):
                async with scoped.begin() as conn:
                    for statement in memory_sql.read_text(encoding="utf-8").replace("public.", "").split(";"):
                        if statement.strip() not in {"", "BEGIN", "COMMIT"}:
                            await conn.execute(text(statement))

            repair_book = "book03"
            async with scoped.begin() as conn:
                await conn.execute(insert(Book).values(
                    id=repair_book, user_id="reader", status="ready", title=repair_book, file_name="test.pdf",
                    file_size=1, file_sha256="a" * 64, file_mime="application/pdf",
                ))
            post_commit = service(saver, memory_maintenance_enabled=True)
            repair_session = await post_commit.create_session("reader", repair_book)
            for number in range(3):
                await post_commit.run_turn("reader", repair_session.id, uuid4(), f"历史问题 {number}", generate=answer)
            missed_id = uuid4()
            missed_question = "提交时存储暂不可用"
            writes_after = []

            async def fail_memory_write(repository, record, *, expected_revision):
                turns = await post_commit._checkpoints.read(repair_session.id)
                writes_after.append(turns[-1].turn_id)
                raise OSError("memory store offline")

            with monkeypatch.context() as fault:
                fault.setattr(PostgresReadingMemoryRepository, "replace", fail_memory_write)
                committed = await post_commit.run_turn(
                    "reader", repair_session.id, missed_id, missed_question, generate=answer,
                )
            assert writes_after == [missed_id]
            assert committed.completed.turn_id == missed_id
            assert await memory_record(repair_session.id) is None

            memory_session = await reading.create_session("reader", "book02")
            source_ids = [uuid4() for _ in range(4)]

            async def long_answer(question, history, evidence):
                return AnswerDraft(evidence.id, "较早的长篇解释" * 800, ("C1", "C2", "C3"))

            for number, source_id in enumerate(source_ids):
                await reading.run_turn("reader", memory_session.id, source_id, f"概念 {number} 是什么？",
                                       generate=long_answer if number < 2 else answer)

            monkeypatch.setattr(settings.llm, "reading_memory_enabled", True)
            reply = '{"status":"answered","paragraphs":[{"text":"解释","citation_ids":["C1"]}]}'
            chat = SimpleNamespace(complete=AsyncMock(return_value=reply))
            _, generate = bind_reading_callbacks(chat, reading, "reader", memory_session.id)
            refresh_id = uuid4()
            await reading.run_turn("reader", memory_session.id, refresh_id, "请继续解释", generate=generate)
            payload = json.loads(chat.complete.await_args.args[1])
            assert payload["history_summary"]["covered_through_turn_id"] == str(source_ids[0])
            assert payload["evidence"][0] == {"id": "C1", "text": "新版"}
            first_record = await memory_record(memory_session.id)
            assert first_record.covered_turn_count == 1

        async with AsyncPostgresSaver.from_conn_string(conninfo) as restarted:
            repaired = service(restarted, memory_maintenance_enabled=True)
            replayed = await repaired.run_turn(
                "reader", repair_session.id, missed_id, missed_question, generate=unexpected,
            )
            assert replayed == committed
            repaired_record = await memory_record(repair_session.id)
            assert repaired_record.covered_turn_count == 1
            await repaired.run_turn("reader", repair_session.id, missed_id, missed_question, generate=unexpected)
            assert (await memory_record(repair_session.id)).revision == repaired_record.revision

            await set_book_status("ready", repair_book)
            current = await repaired._version("reader", repair_book, ready=True)
            bound = repaired.bind_memory("reader", repair_session.id)
            history = await repaired._checkpoints.read(repair_session.id)
            assert await bound.read_summary(history, book_id=repair_book, index_version=current) is None
            assert (await memory_record(repair_session.id)).revision == repaired_record.revision
            await repaired.run_turn("reader", repair_session.id, uuid4(), "再次提问", generate=answer)
            refreshed = await memory_record(repair_session.id)
            assert (refreshed.index_updated_at, refreshed.index_job_id) == current
            assert refreshed.covered_turn_count == 2

            reading = service(restarted)
            _, generate = bind_reading_callbacks(chat, reading, "reader", memory_session.id)
            reused = await reading.run_turn("reader", memory_session.id, uuid4(), "再深入一点", generate=generate)
            assert reused.citations[0].location == "page"
            payload = json.loads(chat.complete.await_args.args[1])
            assert payload["history_summary"] == first_record.summary
            assert payload["history"][0]["question"] == "概念 1 是什么？"
            assert (await memory_record(memory_session.id)).revision == first_record.revision
            await reading.run_turn("reader", memory_session.id, refresh_id, "请继续解释", generate=unexpected)

            async def cancel_after_memory(*args):
                await generate(*args)
                raise asyncio.CancelledError()

            cancelled_id = uuid4()
            with pytest.raises(asyncio.CancelledError):
                await reading.run_turn("reader", memory_session.id, cancelled_id, "取消问题",
                                       generate=cancel_after_memory)
            assert cancelled_id not in {turn.completed.turn_id for turn in await reading.read_history(
                "reader", memory_session.id,
            )}

            current_version = first_record.index_updated_at, first_record.index_job_id
            repo = PostgresReadingMemoryRepository(sessions, "reader", memory_session.id)
            assert await repo.read("book01", current_version) is None
            assert await PostgresReadingMemoryRepository(sessions, "someone", memory_session.id).read(
                "book02", current_version,
            ) is None
            assert await PostgresReadingMemoryRepository(sessions, "reader", first.id).read(
                "book02", current_version,
            ) is None
            await set_book_status("ready", "book02")
            assert await repo.read("book02", current_version) is None
            await reading.run_turn("reader", memory_session.id, uuid4(), "重导后继续", generate=generate)
            latest = await memory_record(memory_session.id)
            assert latest.index_updated_at != first_record.index_updated_at
            winner = await memory_record(memory_session.id)
            revision = latest.revision
            latest.revision = uuid4()
            assert not await repo.replace(latest, expected_revision=first_record.revision)
            winner.revision = uuid4()
            assert sorted(await asyncio.gather(
                repo.replace(latest, expected_revision=revision), repo.replace(winner, expected_revision=revision),
            )) == [False, True]

            async with scoped.begin() as conn:
                await conn.execute(text("ALTER TABLE reading_memory RENAME TO reading_memory_unavailable"))
            try:
                fallback = await reading.run_turn(
                    "reader", memory_session.id, uuid4(), "摘要暂不可用", generate=generate,
                )
                data = json.loads(chat.complete.await_args.args[1])
                assert "history_summary" not in data and len(data["history"]) == 3
                assert fallback.citations[0].location == "page"
            finally:
                async with scoped.begin() as conn:
                    await conn.execute(text("ALTER TABLE reading_memory_unavailable RENAME TO reading_memory"))

            monkeypatch.setattr(settings.llm, "reading_memory_enabled", False)
            _, disabled = bind_reading_callbacks(chat, reading, "reader", memory_session.id)
            await reading.run_turn("reader", memory_session.id, uuid4(), "关闭后继续", generate=disabled)
            assert "history_summary" not in json.loads(chat.complete.await_args.args[1])
            async with scoped.begin() as conn:
                await conn.execute(delete(ReadingSession).where(ReadingSession.id == memory_session.id))
                assert await conn.scalar(select(ReadingMemoryRecord.session_id).where(
                    ReadingMemoryRecord.session_id == memory_session.id,
                )) is None

            restored = await reading.read_history("reader", first.id)
            assert [turn.completed.turn_id for turn in restored] == [completed_id, next_id]
            assert restored[0].citations[0].location == "stale"
            assert restored[0].citations[0].citation.text == "单页"
            assert restored[1].citations[0].location == "page"
            assert restored[1].citations[0].citation.text == "新版"
            assert restored[1].citations[2].location == "passage"

            parent = await reading.create_session("reader", "book02")
            a, b, c, d, x = (uuid4() for _ in range(5))
            for turn_id, question in ((a, "共享甲"), (b, "共享乙"), (c, "父会话丙")):
                await reading.run_turn("reader", parent.id, turn_id, question, generate=answer)
            pinned = await reading._checkpoints.load(parent.id)
            requests = await asyncio.gather(*(reading.create_branch("reader", parent.id, b, "fork-b") for _ in range(2)))
            branch = requests[0][0]
            assert [session.id for session, _ in requests] == [branch.id, branch.id]
            assert sorted(created for _, created in requests) == [False, True]
            assert branch.fork_checkpoint_id == pinned.checkpoint_id
            assert await reading._checkpoints.read(branch.id) == ()
            inherited, _ = await reading.create_branch("reader", branch.id, a, "from-inherited")
            assert inherited.parent_session_id == branch.id
            assert inherited.fork_source_session_id == parent.id
            assert [turn.completed.turn_id for turn in await reading.read_history("reader", inherited.id)] == [a]
            with pytest.raises(ReadingBranchConflict):
                await reading.create_branch("reader", parent.id, a, "fork-b")
            with pytest.raises(ReadingSessionNotFound):
                await reading.create_branch("other-user", parent.id, b, "private")
            with pytest.raises(ReadingForkTurnNotFound):
                await reading.create_branch("reader", branch.id, c, "outside-prefix")
            with pytest.raises(ReadingForkTurnNotFound):
                await reading.create_branch("reader", branch.id, completed_id, "different-book")
            with pytest.raises(ReadingTurnConflict):
                await reading.run_turn("reader", branch.id, a, "共享甲", generate=unexpected)

            captures = {}

            async def branch_chat(system, user, *, stage, **options):
                captures[stage] = json.loads(user)
                if stage == "rewrite":
                    return "书籍原文"
                return json.dumps({"status": "answered", "paragraphs": [{"text": "分支回答", "citation_ids": ["C1"]}]})

            app.state.reading_service = reading
            app.state.reading_chat = SimpleNamespace(complete=AsyncMock(side_effect=branch_chat))
            rewrite_branch, generate_branch = bind_reading_callbacks(app.state.reading_chat, reading, "reader", branch.id)
            await asyncio.gather(
                reading.run_turn("reader", parent.id, d, "父会话丁", generate=answer),
                reading.run_turn("reader", branch.id, x, "分支新问题", rewrite=rewrite_branch, generate=generate_branch),
            )
            assert set(captures) == {"rewrite", "generate"}
            for payload in captures.values():
                assert [item["question"] for item in payload["history"]] == ["共享甲", "共享乙"]
            assert await reading.run_turn("reader", branch.id, x, "分支新问题", generate=unexpected)
            assert [turn.turn_id for turn in await reading._checkpoints.read(branch.id)] == [x]

            async def visible_ids(service, session):
                return [turn.completed.turn_id for turn in await service.read_history("reader", session.id)]

            async with AsyncPostgresSaver.from_conn_string(conninfo) as reconnected:
                restarted = service(reconnected)
                assert await visible_ids(restarted, parent) == [a, b, c, d]
                assert await visible_ids(restarted, branch) == [a, b, x]
                assert (await restarted._checkpoints.load(parent.id, pinned.checkpoint_id)).turns == pinned.turns
                with pytest.raises(ReadingStateUnavailable):
                    await restarted._checkpoints.load(other.id, pinned.checkpoint_id)

            nested, _ = await reading.create_branch("reader", branch.id, x, "from-local")
            assert await visible_ids(reading, nested) == [a, b, x]
            assert await visible_ids(reading, inherited) == [a]

            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                                   headers={"X-User-Id": "reader"}) as client:
                path = f"/api/v1/reading-sessions/{parent.id}/branches"
                assert (await client.post(path, json={"fork_turn_id": str(a)})).status_code == 422
                response = await client.post(path, json={"fork_turn_id": str(a)}, headers={"Idempotency-Key": "api"})
                assert response.status_code == 201
                created = response.json()["data"]
                assert created["parent_session_id"] == str(parent.id)
                assert created["fork_turn_id"] == str(a)
                assert "fork_checkpoint_id" not in created
                replay = await client.post(path, json={"fork_turn_id": str(a)}, headers={"Idempotency-Key": "api"})
                assert replay.status_code == 200 and replay.json()["data"] == created
                assert (await client.get(f"/api/v1/reading-sessions/{created['session_id']}")).json()["data"] == created
                worker_turn = uuid4()
                run = await client.post("/api/v1/runs", headers={"Idempotency-Key": "branch-run"}, json={
                    "session_id": str(branch.id), "turn_id": str(worker_turn), "question": "分支后台问答",
                })
                assert run.status_code == 202
                assert run.json()["data"]["thread_id"].endswith(str(branch.id))
                agent = SimpleNamespace(
                    capabilities=lambda _: ModelCapabilities(context_window=8192, supports_tools=True),
                    count_input_tokens=lambda _: InputTokenCount(tokens=300, precision="exact"),
                    invoke=AsyncMock(return_value=ModelResponse(
                        finish_reason=FinishReason.STOP, message=ModelMessage(role="assistant", content="原文充分"),
                    )),
                )
                monkeypatch.setattr(settings.llm, "reading_turn_max_tokens", None)
                runtime = SimpleNamespace(chat=app.state.reading_chat, reading=reading, runs=run_repo,
                                          runner=RunRunner(), config_version="v1", agent_model=agent)
                assert await build_reading_worker(runtime).run_one()
                detail = await client.get(f"/api/v1/runs/{run.json()['data']['run_id']}")
                assert detail.json()["data"]["status"] == "completed"
                assert [turn.turn_id for turn in await reading._checkpoints.read(branch.id)] == [x, worker_turn]
                assert [item["question"] for item in captures["generate"]["history"]] == ["共享甲", "共享乙", "分支新问题"]
                agent.invoke.assert_awaited_once()
                messages = agent.invoke.await_args.args[0].messages
                assert [message.content for message in messages[1:-1] if message.role == "user"] == [
                    "共享甲", "共享乙", "分支新问题",
                ]

            branch_version = await reading._version("reader", "book02", ready=True)
            await reading.bind_memory("reader", branch.id).reconcile_committed(book_id="book02", index_version=branch_version)
            assert (await memory_record(branch.id)).covered_through_turn_id == a
            assert await memory_record(parent.id) is None

            async with scoped.begin() as conn:
                await conn.execute(update(ReadingSession).where(ReadingSession.id == nested.id).values(fork_checkpoint_id="missing"))
            with pytest.raises(ReadingStateUnavailable):
                await reading.read_history("reader", nested.id)
            with pytest.raises(ReadingStateUnavailable):
                await reading.create_branch("reader", nested.id, a, "unavailable-history")

            async with scoped.begin() as conn:
                await conn.execute(text("ALTER TABLE reading_sessions ADD CHECK (fork_request_key <> 'failed-insert')"))
            with pytest.raises(IntegrityError):
                await reading.create_branch("reader", parent.id, a, "failed-insert")
            async with scoped.begin() as conn:
                assert await conn.scalar(select(ReadingSession.id).where(
                    ReadingSession.fork_request_key.in_(("failed-insert", "unavailable-history")),
                )) is None
            with pytest.raises(IntegrityError):
                async with scoped.begin() as conn:
                    await conn.execute(delete(ReadingSession).where(ReadingSession.id == parent.id))

            async with scoped.begin() as conn:
                await conn.execute(delete(Book).where(Book.id == "book02"))
            async with scoped.begin() as conn:
                assert await conn.scalar(select(ReadingSession.id).where(ReadingSession.book_id == "book02")) is None

            save = ReadingCheckpoints.save

            async def reimport_after_final_check(checkpoints, session_id, turns):
                await set_book_status("parsing")
                await save(checkpoints, session_id, turns)

            monkeypatch.setattr(ReadingCheckpoints, "save", reimport_after_final_check)
            last_id = uuid4()
            last = await reading.run_turn("reader", first.id, last_id, "末问", generate=answer)
            assert last.citations[0].location == "unavailable"
            assert last.citations[0].citation.text == "新版"
            assert [turn.completed.turn_id for turn in await reading.read_history("reader", first.id)] == [
                completed_id, next_id, last_id,
            ]
    finally:
        await locks.dispose()
        await scoped.dispose()
        async with engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await engine.dispose()
