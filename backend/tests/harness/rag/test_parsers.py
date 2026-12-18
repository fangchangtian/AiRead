"""解析阶段的单元测试：质量门、纯文本、Markdown、轻量 PDF、分派回退。

这些测试不连 Redis / PostgreSQL / MinerU，全部用内存数据和假客户端，
所以能在任何环境跑。
"""

from __future__ import annotations

import pymupdf
import pytest

from ai_read_harness.rag.parsing.errors import EncryptedPdfError, TooManyPagesError, UnsupportedFormatError
from ai_read_harness.rag.parsing.markdown import markdown_to_blocks
from ai_read_harness.rag.parsing.pdf_light import extract_pdf_light
from ai_read_harness.rag.parsing.quality import evaluate_pages
from ai_read_harness.rag.parsing.registry import parse_document
from ai_read_harness.rag.parsing.txt import decode_text, text_to_blocks
from ai_read_harness.rag.parsing.types import ParseInput

# --------------------------------------------------------------------------- #
# 质量门
# --------------------------------------------------------------------------- #


def test_quality_rejects_document_with_no_text():
    report = evaluate_pages(["", "   ", ""])

    assert report.passed is False
    assert report.reasons == ("no_text",)


def test_quality_rejects_too_many_empty_pages():
    report = evaluate_pages(["正文内容" * 20, "", ""])

    assert "too_many_empty_pages" in report.reasons


def test_quality_rejects_garbled_text():
    report = evaluate_pages(["\ufffd" * 100])

    assert "garbled_text" in report.reasons


def test_quality_accepts_normal_text():
    report = evaluate_pages(["第一段文字。" * 20])

    assert report.passed is True
    assert report.metrics["chars"] > 0


# --------------------------------------------------------------------------- #
# 纯文本 / Markdown
# --------------------------------------------------------------------------- #


def test_decode_text_supports_gbk():
    text = decode_text("第一章 山雨\n\n夜色渐深。".encode("gbk"))

    assert "第一章 山雨" in text


def test_text_blocks_detect_chapter_headings():
    blocks = text_to_blocks(
        "第一章 山雨\n\n夜色渐深。\n\n第二章 归途"
    )

    assert [block.kind for block in blocks] == [
        "heading",
        "paragraph",
        "heading",
    ]
    assert blocks[0].level == 1


def test_markdown_blocks_cover_common_structures():
    markdown = (
        "# 标题\n\n"
        "第一段。\n\n"
        "| a | b |\n| --- | --- |\n| 1 | 2 |\n\n"
        "```python\nprint(1)\n```\n\n"
        "![插图](images/1.png)"
    )

    blocks = markdown_to_blocks(markdown)

    assert [block.kind for block in blocks] == [
        "heading",
        "paragraph",
        "table",
        "code",
        "image",
    ]
    assert blocks[4].meta["src"] == "images/1.png"


# --------------------------------------------------------------------------- #
# 轻量 PDF
# --------------------------------------------------------------------------- #


def _make_pdf(
    pages: list[list[str]],
    *,
    header: str | None = None,
    footer: str | None = None,
) -> bytes:
    """生成一份带文字层的测试 PDF。"""
    doc = pymupdf.open()
    for lines in pages:
        page = doc.new_page()
        if header:
            page.insert_text((72, 30), header, fontsize=8, fontname="helv")
        y = 100
        for line in lines:
            page.insert_text((72, y), line, fontsize=11, fontname="helv")
            y += 18
        if footer:
            page.insert_text((72, 800), footer, fontsize=8, fontname="helv")
    data = doc.tobytes()
    doc.close()
    return data


def test_pdf_light_extracts_blocks_with_page_numbers():
    data = _make_pdf([["Hello world.", "Second line."], ["Another page."]])

    result = extract_pdf_light(data)

    assert result.page_count == 2
    assert result.blocks[0].page == 1
    assert any("Hello world." in block.text for block in result.blocks)


def test_pdf_light_reconstructs_numbered_paragraphs_with_wide_line_spacing():
    with pymupdf.open() as doc:
        page = doc.new_page()
        for x, y, text in (
            (50, 100, "82. The same"),
            (128, 100, "visual line starts here."),
            (65, 127, "This sentence belongs to the same item."),
            (65, 154, "And this is its last line."),
            (50, 181, "83. Another item starts here."),
            (65, 208, "This is a continuation of item 83."),
            (65, 235, "And it finishes here."),
        ):
            page.insert_text((x, y), text, fontsize=11)
        result = extract_pdf_light(doc.tobytes())

    first, second = result.blocks
    assert first.text == (
        "82. The same visual line starts here. "
        "This sentence belongs to the same item. And this is its last line."
    )
    assert second.text == (
        "83. Another item starts here. This is a continuation of item 83. And it finishes here."
    )
    assert first.page == second.page == 1
    assert first.page_char_start == 0
    assert second.page_char_start == len(first.text) + 2


def test_pdf_light_keeps_separate_columns_apart():
    with pymupdf.open() as doc:
        page = doc.new_page()
        for y, left, right in (
            (100, "The left column", "The right column"),
            (127, "continues here.", "continues separately."),
        ):
            page.insert_text((60, y), left, fontsize=11)
            page.insert_text((300, y), right, fontsize=11)
        result = extract_pdf_light(doc.tobytes())

    assert [block.text for block in result.blocks] == [
        "The left column",
        "The right column",
        "continues here.",
        "continues separately.",
    ]


def test_pdf_light_drops_repeated_header_and_page_number():
    data = _make_pdf(
        [["Body one."], ["Body two."]],
        header="MY BOOK HEADER",
        footer="12",
    )

    result = extract_pdf_light(data)
    text = "\n".join(block.text for block in result.blocks)

    assert "MY BOOK HEADER" not in text
    assert "12" not in text
    assert "Body one." in text


def test_pdf_light_rejects_encrypted_pdf():
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), "secret", fontsize=11, fontname="helv")
    data = doc.tobytes(
        encryption=pymupdf.PDF_ENCRYPT_AES_256,
        owner_pw="owner",
        user_pw="user",
    )
    doc.close()

    with pytest.raises(EncryptedPdfError):
        extract_pdf_light(data)


def test_pdf_light_rejects_too_many_pages():
    data = _make_pdf([["Page one."], ["Page two."]])

    with pytest.raises(TooManyPagesError):
        extract_pdf_light(data, max_pages=1)


# --------------------------------------------------------------------------- #
# 分派与回退
# --------------------------------------------------------------------------- #


class _FakeMineru:
    """假的 MinerU：记录调用次数，返回固定 Markdown。"""

    def __init__(self, markdown: str) -> None:
        self.markdown = markdown
        self.calls = 0

    async def parse_pdf(self, *, data: bytes, file_name: str) -> str:
        self.calls += 1
        return self.markdown


async def test_registry_uses_light_parser_for_text_pdf():
    data = _make_pdf(
        [["Clean text page with enough characters for the quality gate."]]
    )
    fake = _FakeMineru("# 不该被调用")

    document = await parse_document(
        ParseInput(
            book_id="book_1",
            file_name="book.pdf",
            file_mime="application/pdf",
            data=data,
        ),
        mineru_client=fake,
    )

    assert document.parser == "pymupdf"
    assert fake.calls == 0


async def test_registry_falls_back_to_mineru_when_pdf_has_no_text():
    data = _make_pdf([[]])  # 空白页：模拟扫描件
    fake = _FakeMineru("# 第一章\n\nMinerU 抽出的正文。")

    document = await parse_document(
        ParseInput(
            book_id="book_1",
            file_name="scan.pdf",
            file_mime="application/pdf",
            data=data,
        ),
        mineru_client=fake,
    )

    assert document.parser == "mineru"
    assert fake.calls == 1
    assert document.blocks[0].kind == "heading"


async def test_registry_parses_plain_text_without_mineru():
    document = await parse_document(
        ParseInput(
            book_id="book_1",
            file_name="book.txt",
            file_mime="text/plain",
            data="第一章 山雨\n\n夜色渐深。".encode(),
        )
    )

    assert document.parser == "text"
    assert document.blocks[0].kind == "heading"


async def test_registry_rejects_unknown_mime():
    with pytest.raises(UnsupportedFormatError):
        await parse_document(
            ParseInput(
                book_id="book_1",
                file_name="cover.png",
                file_mime="image/png",
                data=b"not a book",
            )
        )
