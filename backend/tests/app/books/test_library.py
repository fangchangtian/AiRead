import asyncio
import io
import os
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from ai_read_harness.storage.postgres import PostgresStore
from app.books.indexing import SearchIndex
from app.books.models import InvalidBook, ReadingAnchor, NotReady, BookVersion
from app.books.parsing import validate, parse
from app.books.workflow import IngestTask, IngestWorkflow
from app.bootstrap.api import create_app
from app.config import Settings
from app.infrastructure.postgres.database import migrate_app
from app.infrastructure.postgres.books import publish_book, _retry_idempotent
from psycopg import OperationalError
from unittest.mock import patch


def epub():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr(
            "META-INF/container.xml",
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="book.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        z.writestr(
            "book.opf",
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata/><manifest><item id="one" href="one.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="one"/></spine></package>',
        )
        z.writestr(
            "one.xhtml",
            '<html xmlns="http://www.w3.org/1999/xhtml"><body><p>Ancient trees</p></body></html>',
        )
    return out.getvalue()


def test_epub():
    data = epub()
    doc = parse(validate("trees.epub", None, data), data)
    assert "Ancient trees" in doc["text"]
    assert doc["pages"] == [0] and not doc["chapters"]


async def test_word_import():
    from hashlib import sha256
    from docx import Document

    word = Document()
    word.add_heading("第一章", 1)
    paragraph = word.add_paragraph("正文🌳")
    paragraph.add_run("加粗").bold = True
    table = word.add_table(rows=1, cols=3)
    table.cell(0, 0).merge(table.cell(0, 1)).text = "树名"
    table.cell(0, 2).text = "银杏"
    word.add_heading("小节", 2)
    word.add_paragraph("结尾")
    stream = io.BytesIO()
    word.save(stream)
    data = stream.getvalue()
    mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    doc = parse(validate("树木.DOCX", mime, data), data)
    assert doc["text"] == "第一章\n正文🌳加粗\n树名\t银杏\n小节\n结尾"
    assert doc["pages"] == []
    assert doc["chapters"] == [
        dict(start=0, level=1, title="第一章"),
        dict(start=doc["text"].index("小节"), level=2, title="小节"),
    ]
    body = doc["text"]
    version = BookVersion(
        book_id="b", version_id="v", length=len(body), pages=[], chapters=doc["chapters"]
    )
    index = SearchIndex()
    levels = {c.start: c.level for c in version.chapters}
    blob = await index.build(body, AsyncMock(), levels=levels)
    identity = sha256(b"v" + index.recipe.encode() + blob).hexdigest()
    hits = await index.search(version, body, (identity, index.recipe, blob), "银杏", 1)
    assert "银杏" in hits[0].text
    assert hits[0].text == body[hits[0].anchor.start:hits[0].anchor.end]


def test_word_invalid_files():
    from docx import Document

    with pytest.raises(InvalidBook, match="另存为"):
        validate("旧版.doc", "application/msword", b"doc")
    with pytest.raises(InvalidBook):
        validate("renamed.docx", None, epub())
    stream = io.BytesIO()
    Document().save(stream)
    data = stream.getvalue()
    with pytest.raises(InvalidBook):
        parse(validate("empty.docx", None, data), data)


def test_pdf():
    import pymupdf

    with pymupdf.open() as pdf:
        for line in ["First chapter", "Second chapter"]:
            pdf.new_page().insert_text((100, 100), line)
        pdf.set_toc([[1, "Part", 1], [2, "Detail", 2]])
        data = pdf.tobytes()
    doc = parse(validate("trees.pdf", "application/pdf", data), data)
    assert doc["text"][doc["pages"][1] :] == "Second chapter"
    assert doc["chapters"][1] == dict(level=2, title="Detail", start=doc["pages"][1])


@pytest.mark.parametrize(
    "name,data",
    [
        ("a.pdf", b"oops"),
        ("a.epub", b"bad"),
        ("a.txt", b"\x00"),
        ("a.txt", b"\xff"),
        ("../a.pdf", b"%PDF-"),
        ("a.html", b"<h1>"),
        ("a.txt", b" "),
    ],
)
def test_bad_upload(name, data):
    with pytest.raises(InvalidBook):
        validate(name, None, data)


def test_anchor():
    with pytest.raises(ValidationError):
        ReadingAnchor(book_id="a", version_id="1", start=2, end=1)


async def test_semantic_only_and_integrity():
    from hashlib import sha256

    class Model:
        async def embed(self, texts):
            return [[0.0, 1.0] for _ in texts]

    index = SearchIndex(embedder=Model(), model="fixture-v1")
    body = "原文"
    version = BookVersion(book_id="b", version_id="v", length=2, pages=[], chapters=[])
    blob = await index.build(body, AsyncMock())
    identity = sha256(b"v" + index.recipe.encode() + blob).hexdigest()
    [hit] = await index.search(
        version, body, (identity, index.recipe, blob), "meaning", 1
    )
    assert hit.keyword_rank is None and hit.vector_rank == 1
    with pytest.raises(NotReady):
        await index.search(
            version, body, (identity, index.recipe, blob + b"x"), "meaning", 1
        )


def test_postgres_books():
    dsn = os.environ.get("TEST_BOOKS_POSTGRES_URL")
    if not dsn:
        pytest.skip("Requires a disposable books database")
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(exercise(dsn))


async def exercise(dsn):
    async with PostgresStore.connect(dsn) as store:
        await store.migrate()
    await migrate_app(SecretStr(dsn))
    await migrate_app(SecretStr(dsn))
    app = create_app(
        Settings(
            _env_file=None,
            app_database_url=dsn,
            app_books_enabled=True,
            app_dev_auth=True,
        )
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http,
    ):
        assert (await http.get("/books")).status_code == 401
        http.headers["X-User-Id"] = "alice"
        text = "# 第一部分\n## 🌲树林\n" + "古树。" * 600 + "稀有植物"

        async def upload():
            res = await http.post(
                "/books", files={"file": ("trees.md", text.encode(), "text/markdown")}
            )
            assert res.status_code == 200, res.text
            return res.json()["data"]["book_id"]

        book, again = await asyncio.gather(upload(), upload())
        assert book == again
        path = "/books/" + book
        assert (await http.get(path + "/structure")).status_code == 409
        task = dict(task_type="books.ingest", input={"book_id": book})
        headers = {"Idempotency-Key": "trees"}
        other = {"X-User-Id": "bob"}
        assert (
            await http.post("/tasks", json=task, headers={**headers, **other})
        ).status_code == 404
        resp = await http.post("/tasks", json=task, headers=headers)
        assert resp.status_code == 202, resp.text
        assert (await http.post("/tasks", json=task, headers=headers)).json()[
            "data"
        ] == resp.json()["data"]
        async with asyncio.timeout(20):
            while True:
                snapshot = (await http.get(resp.headers["location"])).json()["data"]
                if snapshot["status"] not in ("running", "queued", "finalizing"):
                    break
                await asyncio.sleep(0.1)
        assert snapshot["status"] == "succeeded", snapshot
        result = snapshot["result"]
        version = result["version_id"]
        structure = (await http.get(path + "/structure")).json()["data"]
        assert structure["length"] == len(text)
        assert len(structure["chapters"]) == 2
        assert (await http.get(path + "/read?start=99999")).status_code == 422
        assert (await http.get(path + "/read?version_id=wrong")).status_code == 404
        assert (await http.get(path + "/read", headers=other)).status_code == 404
        assert (await http.get("/books", headers=other)).json()["data"] == []
        assert (
            await http.post(path + "/search", json={"query": "植物"}, headers=other)
        ).status_code == 404
        hit = (await http.post(path + "/search", json={"query": "稀有植物"})).json()[
            "data"
        ][0]
        anchor = ReadingAnchor(**hit["anchor"])
        assert anchor.version_id == version and hit["headings"] == [
            "第一部分",
            "🌲树林",
        ]
        assert hit["keyword_rank"] == 1 and hit["vector_rank"] == 1
        read = (
            await http.get(
                path + "/read",
                params=dict(
                    start=anchor.start,
                    length=anchor.end - anchor.start,
                    version_id=version,
                ),
            )
        ).json()["data"]
        assert read["text"] == hit["text"] == text[anchor.start : anchor.end]
        library = app.state.task_runtime.books
        workflow = IngestWorkflow(library.store, SearchIndex(size=400))
        frozen = await IngestTask(workflow).prepare_input(
            SimpleNamespace(user_id="alice", input=task["input"])
        )
        candidate = await workflow.resume(frozen, context=AsyncMock())
        assert (
            candidate.version_id == version and candidate.index_id != result["index_id"]
        )
        assert (await library.store.get("alice", book)).index_id == result["index_id"]
        assert (await library.resolve("alice", anchor)).text == hit["text"]
        delivery = SimpleNamespace(
            input=task["input"], result=candidate.model_dump(), user_id="alice"
        )
        with pytest.raises(RuntimeError, match="abort"):
            async with library.store.pool.connection() as conn:
                await publish_book(conn, delivery)
                raise RuntimeError("abort")
        assert (await library.store.get("alice", book)).index_id == result["index_id"]
        async with library.store.pool.connection() as conn:
            await publish_book(conn, delivery)
        assert (await library.store.get("alice", book)).index_id == candidate.index_id
        assert (await library.resolve("alice", anchor)).text == hit["text"]
        changed = dict(text="重新解析后的原文", pages=[], chapters=[])
        with patch("app.books.workflow.parse", return_value=changed):
            new = await workflow.run(frozen, context=AsyncMock())
        assert new.version_id != version
        assert (
            await http.get(path + "/read", params={"version_id": new.version_id})
        ).status_code == 404
        delivery.result = new.model_dump()
        async with library.store.pool.connection() as conn:
            await publish_book(conn, delivery)
        assert (await library.resolve("alice", anchor)).text == hit["text"]
        assert (await library.read("alice", book, 0, 100)).text == changed["text"]


async def test_batch_boundary():
    from hashlib import sha256

    body = "水" * 10000 + "稀有植物"
    index = SearchIndex(size=256)
    version = BookVersion(
        book_id="b", version_id="v", length=len(body), pages=[], chapters=[]
    )
    context = AsyncMock()
    blob = await index.build(body, context)
    assert context.ensure_active.await_count >= 2
    identity = sha256(b"v" + index.recipe.encode() + blob).hexdigest()
    [hit] = await index.search(
        version, body, (identity, index.recipe, blob), "稀有植物", 1
    )
    assert hit.anchor.end == len(body) and hit.keyword_rank == 1


async def test_transient_storage_failure():
    op = AsyncMock(side_effect=[OperationalError(), 42])
    assert await _retry_idempotent(op)() == 42
    cancelled = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await _retry_idempotent(cancelled)()
    cancelled.assert_awaited_once()
