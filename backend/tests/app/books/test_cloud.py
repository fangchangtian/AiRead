import io
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pymupdf
import pytest
from pydantic import SecretStr

from app.books.indexing import SearchIndex
from app.books.models import BookVersion, InvalidBook
from app.books.parsing import NeedsOCR, from_ocr
from app.books.service import Library
from app.books.workflow import IngestWorkflow, IngestTask
from app.infrastructure.documents import DashScope, MinerU, ProviderFailure
from app.reading.agent.tools import Access, ReadingToolScope, registry


def synthetic_page():
    with pymupdf.open() as raw, pymupdf.open() as scan:
        p = raw.new_page(width=550, height=350)
        p.insert_text((36, 105), "Violet Lantern", fontsize=27)
        p.insert_text(
            (36, 165), "The light appears at sunset by the river.", fontsize=19
        )
        scan.new_page(width=550, height=350).insert_image(
            p.rect, pixmap=p.get_pixmap(matrix=pymupdf.Matrix(2, 2))
        )
        return scan.tobytes(deflate=True)


async def exercise(ocr, embedder):
    store = AsyncMock()
    store.source.return_value = ("pdf", synthetic_page(), "synthetic")
    cloud = SearchIndex(embedder=embedder, model="dashscope-text-embedding-v3-1024")
    library = Library(store, SearchIndex(), cloud)
    flow = IngestWorkflow(store, library.index, cloud, ocr)
    task = IngestTask(flow)
    req = SimpleNamespace(user_id="guest_demo", input={"book_id": "b" * 32})
    await task.authorize(req)
    ctx = AsyncMock()
    with pytest.raises(NeedsOCR):
        await flow.run(await task.prepare_input(req), context=ctx)
    req.input["external"] = True
    await task.authorize(req)
    frozen = await task.prepare_input(req)
    with pytest.raises(InvalidBook):
        await flow.resume(frozen, context=ctx)
    await flow.run(frozen, context=ctx)
    user, book, vid, doc, iid, recipe, blob = store.stage.await_args.args
    body = doc["text"]
    version = BookVersion(
        book_id=book,
        version_id=vid,
        length=len(body),
        pages=doc["pages"],
        chapters=doc["chapters"],
    )
    assert "lantern" in body.lower() and version.pages == [0]
    store.document.return_value = version, body, (iid, recipe, blob)

    async def search(scope, bound):
        access = Access(library, ReadingToolScope(user, book, vid, scope, bound))
        binding = (
            registry(access)
            .view(None, allowed_names=["book__search"])
            .resolve("book__search")
        )
        return await binding.handler(
            SimpleNamespace(arguments={"query": "purple lamp"}), None
        )

    result = await search("FULL_BOOK", len(body))
    assert result["hits"] and any(
        "lantern" in h["text"].lower() for h in result["hits"]
    )
    limited = await search("UP_TO_POSITION", 5)
    assert all(h["end"] <= 5 for h in limited["hits"])


async def test_external_ingest(monkeypatch):
    monkeypatch.setattr("app.infrastructure.documents.asyncio.sleep", AsyncMock())
    calls = []

    def respond(r):
        calls.append(r.url.host)
        if r.url.host == "dashscope.aliyuncs.com":
            data = json.loads(r.content)
            assert len(data["input"]) <= 10
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"index": i, "embedding": [1.0] * 1024}
                        for i in reversed(range(len(data["input"])))
                    ]
                },
            )
        if r.url.host == "mineru.net":
            data = (
                {"batch_id": "one", "file_urls": ["https://files.mineru.net/input"]}
                if r.method == "POST"
                else {
                    "extract_result": [
                        {
                            "state": "done",
                            "full_zip_url": "https://files.mineru.net/output",
                        }
                    ]
                }
            )
            return httpx.Response(200, json={"code": 0, "data": data})
        assert "authorization" not in r.headers
        if r.method == "PUT":
            return httpx.Response(200)
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            z.writestr(
                "document_content_list.json",
                json.dumps(
                    [
                        {"page_idx": 0, "text": "Violet Lantern", "text_level": 1},
                        {"page_idx": 0, "text": "A river."},
                    ]
                ),
            )
        return httpx.Response(200, content=out.getvalue())

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        key = SecretStr("fixture")
        await exercise(MinerU(client, key), DashScope(client, key))
    assert calls.count("mineru.net") == 2
    assert calls.count("dashscope.aliyuncs.com") == 2


async def test_malformed_vector():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200, json={"data": [{"index": 0, "embedding": [1]}]}
            )
        )
    ) as c:
        with pytest.raises(ProviderFailure):
            await DashScope(c, SecretStr("fake")).embed(["sample"])


def test_ocr_offsets():
    doc = from_ocr(
        [
            {"page_idx": 0, "text": "一𠮷"},
            {"page_idx": 1, "text": "第二章", "text_level": 1},
        ],
        2,
    )
    assert doc["chapters"][0]["start"] == doc["pages"][1] == 3
    with pytest.raises(InvalidBook):
        from_ocr([{"page_idx": 2, "text": "bad"}], 2)
