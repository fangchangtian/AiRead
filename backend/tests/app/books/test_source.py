import pytest
from unittest.mock import AsyncMock
from hashlib import sha256

from app.books.indexing import SearchIndex, _rows
from app.books.models import BookVersion, InvalidBook
from app.books.parsing import parse, validate
from ai_read_harness.rag.parsing.source import source_windows
from ai_read_harness.rag.chunking.chunker import chunk_document
from ai_read_harness.rag.chunking.options import ChunkingOptions


@pytest.mark.parametrize("encoding", ["gb18030", "utf-16", "utf-8-sig"])
def test_source_encoding(encoding):
    text = "  第一章 山雨  \n\n\n雨。\n第二章 水\n水。\n"
    raw = text.replace("\n", "\r\n").encode(encoding)
    doc = parse(validate("rain.txt", None, raw), raw)
    assert doc["text"] == text
    assert [c["start"] for c in doc["chapters"]] == [0, text.index("第二章")]


def test_fences():
    body = "# 一\n~~~md\n# 假标题\n~~~\n## 二"
    assert [c["title"] for c in parse("md", body.encode())["chapters"]] == ["一", "二"]


def test_pdf_gate_and_layout():
    import pymupdf

    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((50, 60), "Ocean", fontsize=26)
        page.insert_text(
            (50, 120), "A first line.\nA second line.\nA third line.", fontsize=11
        )
        doc = parse("pdf", pdf.tobytes())
        assert doc["chapters"][0]["title"] == "Ocean"
        pdf.new_page()
        pdf.new_page()
        with pytest.raises(InvalidBook):
            parse("pdf", pdf.tobytes())


async def test_original_spans():
    body = "  第一章 水\n\n𠮷水。  \n\n\n第二章 火\n  𠮷水。  \n"
    cut = body.index("第二章")
    [(_, doc)] = source_windows(body, levels={0: 1, cut: 1}, pages=[0, cut])
    for mode in ["legacy", "paragraph-v2"]:
        chunks = await chunk_document(doc, ChunkingOptions(strategy=mode))
        assert [c.page_start for c in chunks] == [1, 2]
        assert all(body[c.char_start : c.char_end] == c.text for c in chunks)
        assert chunks[1].char_start == cut
    index = SearchIndex()
    blob = await index.build(body, AsyncMock(), levels={0: 1, cut: 1})
    assert [a for a, b, *_ in _rows(blob)] == [2, cut]
    v = BookVersion(
        book_id="b", version_id="v", length=len(body), pages=[], chapters=[]
    )
    hits = index.search_range(v, body, 0, cut, "水", 5)
    assert hits and all(h.anchor.end <= cut and "火" not in h.text for h in hits)
    old = "paragraph-batched-v1/900/local-char-1-2"
    identity = sha256(b"v" + old.encode() + blob).hexdigest()
    assert await index.search(v, body, (identity, old, blob), "水", 1)


async def test_paginated_wraps_preserve_paragraphs_and_offsets():
    rows = ["大家好，我们开启\n《韩昌黎文集》。巅峰时\n期，回顾历史。", "生活在大唐建\n立之后。"]
    body = "\n  \n".join(rows)
    base = 4821
    [(_, doc)] = source_windows(body, levels={}, pages=[base - 10], offset=base)
    options = SearchIndex().options
    chunks = await chunk_document(doc, options)
    assert [c.text for c in chunks] == rows
    assert all(body[c.char_start:c.char_end] == c.text for c in chunks)
    assert chunks[1].page_spans[0].start == 10 + body.index(rows[1])

    class Model:
        async def embed(self, texts):
            assert texts == rows
            return [[1, 0], [0, 1]]

    semantic = await chunk_document(doc, options, embedder=Model())
    assert [c.text for c in semantic] == rows


def test_line_grouping_respects_headings_pages_and_plain_text():
    body = "甲\n乙\n章\n丙\n丁"
    for pages, expected in [([], list("甲乙章丙丁")), ([0, 8], ["甲\n乙", "章", "丙", "丁"])]:
        [(_, doc)] = source_windows(body, levels={4: 1}, pages=pages)
        assert [b.text for b in doc.blocks] == expected


async def test_semantic_windows_keep_original_coordinates():
    class Model:
        async def embed(self, texts):
            return [[1, int("海" in text)] for text in texts]

    body = ("星空。\n海水。\n" * 60) + "山川。"
    index = SearchIndex(embedder=Model(), model="offline", size=256)
    blob = await index.build(body, AsyncMock())
    end = 0
    for a, b, *_ in _rows(blob):
        assert 0 <= a < b <= len(body) and b - a <= 256
        assert not body[end:a].strip()
        end = b
    assert end == len(body)


def test_binary_rejected():
    with pytest.raises(InvalidBook):
        validate("bad.txt", None, b"\x01\x02\x03")
