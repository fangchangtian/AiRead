"""解析分派：按文件类型选解析器；PDF 走“先轻后重 + 质量门”。

具体规则：
- txt / md：直接解码，按章节行和空行结构化，不调外部服务；
- PDF：先 PyMuPDF 轻量抽取 → 质量门通过就直接用；
  不通过才调 MinerU，MinerU 的结果再过一次质量门；
- 其它类型：暂不支持，抛 UNSUPPORTED_FORMAT。

这一层只负责“怎么解析”，不写数据库、不上报进度、不做重试。
进度和失败处理属于 worker 的 pipeline（不在本步范围内）。
"""

from __future__ import annotations

import asyncio

from structlog import get_logger

from ai_read_harness.rag.parsing.errors import (
    NoTextLayerError,
    UnsupportedFormatError,
)
from ai_read_harness.rag.parsing.markdown import markdown_to_blocks
from ai_read_harness.rag.parsing.ports import MarkdownParser
from ai_read_harness.rag.parsing.pdf_light import extract_pdf_light
from ai_read_harness.rag.parsing.quality import QualityReport, evaluate_pages
from ai_read_harness.rag.parsing.txt import decode_text, text_to_blocks
from ai_read_harness.rag.parsing.types import ParseInput, ParseOptions, ParsedDocument

logger = get_logger(__name__)

_PDF_MIME = "application/pdf"
_TEXT_MIMES = frozenset({"text/plain", "text/markdown"})
_MARKDOWN_MIMES = frozenset({"text/markdown"})


async def parse_document(
    source: ParseInput,
    *,
    options: ParseOptions | None = None,
    mineru_client: MarkdownParser | None = None,
) -> ParsedDocument:
    """解析文档，必要时调用宿主提供的 Markdown 解析器。"""
    opts = options or ParseOptions()
    mime = (source.file_mime or "").strip().lower()

    if mime == _PDF_MIME:
        return await _parse_pdf(source, opts, mineru_client)

    if mime in _TEXT_MIMES:
        return _parse_text(source, opts, is_markdown=mime in _MARKDOWN_MIMES)

    raise UnsupportedFormatError(
        f"暂不支持的文件类型：{source.file_mime or '未知'}"
    )


async def _parse_pdf(
    source: ParseInput,
    options: ParseOptions,
    mineru_client: MarkdownParser | None,
) -> ParsedDocument:
    """PDF：先轻量抽取，质量不过再回退 MinerU。"""
    # PyMuPDF 是同步 CPU 操作，放到线程里，别卡住 worker 的事件循环。
    light = await asyncio.to_thread(
        extract_pdf_light,
        source.data,
        max_pages=options.max_pages,
    )
    report = _evaluate(light.page_texts, options)

    if report.passed:
        return ParsedDocument(
            blocks=light.blocks,
            parser="pymupdf",
            page_count=light.page_count,
            quality=report,
        )

    logger.warning(
        "parse_light_rejected",
        book_id=source.book_id,
        reasons=list(report.reasons),
        metrics=report.metrics,
    )

    if mineru_client is None:
        raise NoTextLayerError("没有配置可用的 PDF 回退解析器")
    markdown = await mineru_client.parse_pdf(
        data=source.data,
        file_name=source.file_name,
    )
    blocks = markdown_to_blocks(markdown)
    if not blocks:
        raise NoTextLayerError("MinerU 没有返回可用的 Markdown 内容")

    # 兜底结果也要过一遍质量门：OCR 也可能整本抽空。
    fallback_report = _evaluate((markdown,), options)
    if not fallback_report.passed:
        raise NoTextLayerError(
            "MinerU 也没有抽出可用文字，可能是扫描件或图片版 PDF"
        )

    return ParsedDocument(
        blocks=blocks,
        parser="mineru",
        page_count=light.page_count,
        quality=fallback_report,
    )


def _parse_text(
    source: ParseInput,
    options: ParseOptions,
    *,
    is_markdown: bool,
) -> ParsedDocument:
    """txt / md：解码后直接结构化，不调 MinerU。"""
    text = decode_text(source.data)
    blocks = markdown_to_blocks(text) if is_markdown else text_to_blocks(text)
    if not blocks:
        raise NoTextLayerError("文本文件里没有可用的内容")

    # 纯文本没有“页”的概念：只检查整体是否为空 / 乱码，
    # 不能用每页最少字符数去卡一首短诗。
    report = evaluate_pages(
        (text,),
        min_chars_per_page=0,
        max_empty_page_ratio=1.0,
        max_garbled_ratio=options.max_garbled_ratio,
    )
    if not report.passed:
        raise NoTextLayerError("文本内容无法识别")

    return ParsedDocument(
        blocks=blocks,
        parser="markdown" if is_markdown else "text",
        page_count=None,
        quality=report,
    )


def _evaluate(pages: tuple[str, ...] | list[str], options: ParseOptions) -> QualityReport:
    """按配置里的阈值跑质量门。"""
    return evaluate_pages(
        pages,
        min_chars_per_page=options.min_chars_per_page,
        max_empty_page_ratio=options.max_empty_page_ratio,
        max_garbled_ratio=options.max_garbled_ratio,
    )
