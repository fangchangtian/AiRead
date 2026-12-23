"""轻量 PDF 抽取：用 PyMuPDF 直接从文字层取文本（不调外部服务）。

为什么先走这条路？
大多数 PDF 是排版软件导出的，自带文字层；几秒、免费、本地、页码精确。
只有质量门判定“抽不出可用文字”时，才回退到 MinerU。

这一步负责的“清洗”：
- 去掉跨页重复的页眉 / 页脚，以及纯页码行；
- 合并被硬换行拆开的段落（中文直接拼，英文去掉行尾连字符）；
- 用字号 + “第X章”正则识别标题，给切分器提供结构；
- 每页保留 1-based 页码，后面写 Milvus 时能用作引用定位。

不做什么：双栏重排、表格还原、公式识别——这些交给 MinerU。
"""

from __future__ import annotations

import re
import statistics
from collections import Counter
from dataclasses import dataclass, replace

import pymupdf

from ai_read_harness.rag.parsing.errors import (
    EncryptedPdfError,
    InvalidPdfError,
    TooManyPagesError,
)
from ai_read_harness.rag.parsing.types import Block

# 页眉页脚所在的垂直范围：页面高度的顶部 / 底部 10%。
_MARGIN_RATIO = 0.10

# 纯页码行，例如 "12"、"- 12 -"、"· 12 ·"。
_PAGE_NUMBER_RE = re.compile(r"^\s*[-—–·]?\s*\d{1,4}\s*[-—–·]?\s*$")

# 章节标题：“第 3 章 山雨”“第十二回”等。
_CHAPTER_RE = re.compile(
    r"^第\s*[0-9零〇一二三四五六七八九十百千两]+\s*[章节回卷篇幕]"
    r"(?:\s|$|[：:、.．])"
)

_LIST_ITEM_RE = re.compile(
    r"^(?:\d{1,4}(?:[、）]|\.(?=$|\s|[\u3400-\u9fff]))"
    r"|[（(][\d一二三四五六七八九十]+[）)])"
)
_SENTENCE_END_RE = re.compile(r"[。！？.!?][”’）】》」』\"']*$")

# 标题末尾通常没有这些标点；有，说明更像是正文。
_TRAILING_PUNCT_RE = re.compile(r"[。！？!?…；;：:，,、]$")

_CJK_RANGES = (
    (0x2E80, 0x9FFF),    # 部首、汉字
    (0xF900, 0xFAFF),    # 兼容汉字
    (0xFF00, 0xFFEF),    # 全角符号
    (0x3000, 0x303F),    # 中文标点
)


@dataclass(frozen=True, slots=True)
class _Line:
    """页面上的一行文字（PyMuPDF 的 line 级信息）。"""

    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    size: float

    @property
    def height(self) -> float:
        return max(self.y1 - self.y0, 1.0)


@dataclass(frozen=True, slots=True)
class LightPdfResult:
    """轻量抽取的结果：结构块 + 每页清洗后的文本。"""

    blocks: tuple[Block, ...]
    page_texts: tuple[str, ...]
    page_count: int


def extract_pdf_light(data: bytes, *, max_pages: int = 2000) -> LightPdfResult:
    """从 PDF 文字层抽取结构块。

    这是同步的 CPU 操作；在事件循环里调用时请用 `asyncio.to_thread`
    包一层，避免阻塞其它任务。
    """
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:  # pymupdf 抛的异常类型不稳定，统一翻译成业务错误
        raise InvalidPdfError() from exc

    try:
        if doc.needs_pass:
            raise EncryptedPdfError()
        if doc.page_count > max_pages:
            raise TooManyPagesError(
                f"PDF 共 {doc.page_count} 页，超过上限 {max_pages} 页"
            )

        pages: list[list[_Line]] = []
        heights: list[float] = []
        for page in doc:
            pages.append(_page_lines(page))
            heights.append(float(page.rect.height))

        pages = _strip_margin_noise(pages, heights)
        base_size = _body_font_size(pages)

        blocks: list[Block] = []
        page_texts: list[str] = []
        for number, lines in enumerate(pages, start=1):
            page_blocks, page_text = _blocks_from_lines(
                _merge_visual_lines(lines, base_size),
                base_size=base_size,
                page_number=number,
            )
            page_offset = 0
            for block in page_blocks:
                blocks.append(replace(block, page_char_start=page_offset))
                page_offset += len(block.text) + 2
            page_texts.append(page_text)

        return LightPdfResult(
            blocks=tuple(blocks),
            page_texts=tuple(page_texts),
            page_count=doc.page_count,
        )
    finally:
        doc.close()


def reading_headings(page: pymupdf.Page, text: str):
    """Use layout only as evidence. Never shift the reader's glyph offsets."""
    lines = _page_lines(page)
    base = _body_font_size([lines])
    candidates = {line.text:_heading_level(line,base) for line in lines if _is_heading(line,base)}
    for match in re.finditer(r"[^\n]+",text):
        title = match.group().strip()
        if title in candidates:
            yield match.start(), candidates[title], title


def _page_lines(page: pymupdf.Page) -> list[_Line]:
    """取一页的 line 级文本，保留字号和坐标。"""
    raw = page.get_text("dict",flags=pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES)
    lines: list[_Line] = []

    for block in raw.get("blocks", []):
        if block.get("type") != 0:  # 0 是文字块，图片块直接跳过
            continue
        for line in block.get("lines", []):
            spans = line.get("spans") or []
            text = "".join(span.get("text", "") for span in spans).strip()
            if not text:
                continue
            bbox = line.get("bbox") or (0.0, 0.0, 0.0, 0.0)
            x0, y0, x1, y1 = (float(value) for value in bbox)
            size = max(
                (float(span.get("size", 0.0)) for span in spans),
                default=0.0,
            )
            lines.append(_Line(text, x0, y0, x1, y1, size))

    return lines


def _strip_margin_noise(
    pages: list[list[_Line]],
    heights: list[float],
) -> list[list[_Line]]:
    """去掉重复出现的页眉页脚，以及纯页码行。

    只删“跨页重复”的页边文字：第一章标题可能也在顶部，但它只出现一次，
    不能误删；反过来，每页都出现的“某某出版社”就是页眉。
    """
    counts: Counter[str] = Counter()
    for lines, height in zip(pages, heights):
        seen: set[str] = set()
        for line in lines:
            if _in_margin(line, height):
                key = _normalize_key(line.text)
                if key:
                    seen.add(key)
        counts.update(seen)

    repeated = {key for key, count in counts.items() if count >= 2}

    cleaned: list[list[_Line]] = []
    for lines, height in zip(pages, heights):
        kept: list[_Line] = []
        for line in lines:
            if _PAGE_NUMBER_RE.match(line.text):
                continue
            key = _normalize_key(line.text)
            if _in_margin(line, height) and key in repeated:
                continue
            kept.append(line)
        cleaned.append(kept)

    return cleaned


def _in_margin(line: _Line, page_height: float) -> bool:
    margin = page_height * _MARGIN_RATIO
    return line.y1 <= margin or line.y0 >= page_height - margin


def _normalize_key(text: str) -> str:
    """把数字统一成 #，用来识别“页码变了但页眉没变”的重复行。"""
    return re.sub(r"\d+", "#", re.sub(r"\s+", " ", text)).strip().lower()


def _body_font_size(pages: list[list[_Line]]) -> float:
    """正文的典型字号：所有保留行的字号中位数。"""
    sizes = [line.size for lines in pages for line in lines if line.size > 0]
    if not sizes:
        return 12.0
    return float(statistics.median(sizes))


def _is_cjk(char: str) -> bool:
    code = ord(char)
    return any(start <= code <= end for start, end in _CJK_RANGES)


def _is_heading(line: _Line, base_size: float) -> bool:
    text = line.text.strip()
    if not text or len(text) > 60:
        return False

    if len(text) <= 40 and _CHAPTER_RE.match(text):
        return True

    if base_size > 0 and line.size >= base_size * 1.2:
        # 字号明显更大、且没有句末标点，才当标题。
        return not _TRAILING_PUNCT_RE.search(text)
    return False


def _heading_level(line: _Line, base_size: float) -> int:
    if _CHAPTER_RE.match(line.text):
        return 1
    if base_size > 0 and line.size >= base_size * 1.5:
        return 1
    return 2


def _merge_visual_lines(lines: list[_Line], base_size: float) -> list[_Line]:
    """拼接阅读顺序中相邻的同一行文字框，保留栏间的空隙。"""
    merged: list[_Line] = []
    for line in lines:
        if merged:
            previous = merged[-1]
            left, right = sorted((previous, line), key=lambda part: part.x0)
            center_delta = abs((left.y0 + left.y1) - (right.y0 + right.y1)) / 2
            gap = right.x0 - left.x1
            bare_marker = _LIST_ITEM_RE.fullmatch(left.text)
            max_gap = base_size * (2 if bare_marker else 1.5)
            if center_delta <= min(left.height, right.height) / 3 and (
                -0.15 * base_size <= gap <= max_gap
            ):
                merged[-1] = _Line(
                    text=(
                        f"{left.text} {right.text}"
                        if bare_marker
                        else _join_text(left.text, right.text, wrapped=False)
                    ),
                    x0=left.x0,
                    y0=min(left.y0, right.y0),
                    x1=max(left.x1, right.x1),
                    y1=max(left.y1, right.y1),
                    size=max(left.size, right.size),
                )
                continue
        merged.append(line)
    return merged


def _page_line_gap(lines: list[_Line], base_size: float) -> float:
    """从对齐的相邻正文行估计页内行距，跳过明显的段间空白。"""
    gaps = [
        current.y0 - previous.y1
        for previous, current in zip(lines, lines[1:])
        if abs(current.x0 - previous.x0) < base_size * 0.5
        and max(current.size, previous.size) < base_size * 1.2
        and 0 <= current.y0 - previous.y1 <= base_size * 2
    ]
    return statistics.median(gaps) if len(gaps) >= 2 else base_size * 0.7


def _continues(previous: _Line, current: _Line, base_size: float, line_gap: float) -> bool:
    """判断 current 是否还是 previous 所在的段落。"""
    gap = current.y0 - previous.y1
    indent = current.x0 - previous.x0
    horizontal_overlap = min(current.x1, previous.x1) - max(current.x0, previous.x0)
    previous_starts_item = _LIST_ITEM_RE.match(previous.text)
    short_finished_line = (
        not previous_starts_item
        and current.x1 - previous.x1 > base_size * 2
        and _SENTENCE_END_RE.search(previous.text)
    )
    return (
        current.y0 > previous.y0
        and gap <= max(previous.height * 0.7, line_gap + base_size * 0.25)
        and horizontal_overlap > 0
        and indent < base_size * (3 if previous_starts_item else 1)
        and not _LIST_ITEM_RE.match(current.text)
        and not short_finished_line
    )


def _join_text(left: str, right: str, *, wrapped: bool = True) -> str:
    """把两行拼成一句话。

    - 英文行尾连字符：`inter-\nesting` → `interesting`；
    - 中文之间不加空格（加了反而让检索的分词变怪）；
    - 其它情况补一个空格。
    """
    if not left:
        return right
    if not right:
        return left

    if left.endswith("-") and right[:1].islower():
        if not wrapped:
            return left + right
        return left[:-1] + right
    if _is_cjk(left[-1]) or _is_cjk(right[0]):
        return left + right
    return f"{left} {right}"


def _blocks_from_lines(
    lines: list[_Line],
    *,
    base_size: float,
    page_number: int,
) -> tuple[list[Block], str]:
    """把一行行文字拼成标题 / 段落块，并返回本页清洗后的纯文本。"""
    blocks: list[Block] = []
    buffer: list[_Line] = []
    line_gap = _page_line_gap(lines, base_size)

    def flush() -> None:
        if not buffer:
            return
        text = buffer[0].text
        for line in buffer[1:]:
            text = _join_text(text, line.text)
        if text:
            blocks.append(
                Block(kind="paragraph", text=text, page=page_number)
            )
        buffer.clear()

    for line in lines:
        if _is_heading(line, base_size):
            flush()
            blocks.append(
                Block(
                    kind="heading",
                    text=line.text,
                    level=_heading_level(line, base_size),
                    page=page_number,
                )
            )
            continue

        if buffer and not _continues(buffer[-1], line, base_size, line_gap):
            flush()
        buffer.append(line)

    flush()

    page_text = "\n".join(line.text for line in lines)
    return blocks, page_text
