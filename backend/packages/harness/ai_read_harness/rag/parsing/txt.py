"""纯文本直读：txt 文件不进 MinerU，只做解码和轻量结构化。

为什么？
- txt 本来就没有版面，MinerU 的 OCR / 版面分析用不上；
- 调外部服务要排队、要花钱，还多一个故障点；
- 转 Markdown 反而会把正文里的 `#`、`*` 当成格式。

这一步真正要做的是：
- 认编码（中文 txt 常见 GBK / GB18030，不能默认 UTF-8）；
- 统一换行、去掉多余空白；
- 识别“第一章 / 序言 / 附录”这类章节行，给切分器提供标题层级。
"""

from __future__ import annotations

import re

from ai_read_harness.rag.parsing.errors import (
    EmptyDocumentError,
    UnsupportedEncodingError,
)
from ai_read_harness.rag.parsing.types import Block

# 按“最可能且最安全”的顺序尝试。utf-8-sig 同时兼容带 BOM 和不带 BOM。
_ENCODINGS = ("utf-8-sig", "gb18030")

# 章节标题：单独成行，且不超过 40 字，避免把正文里“第一章讲的是……”误判。
_PLAIN_HEADING_RE = re.compile(
    r"^(?:"
    r"第\s*[0-9零〇一二三四五六七八九十百千两]+\s*[章节回卷篇幕]"
    r"|序言|序章|前言|楔子|引子|后记|尾声"
    r"|附录[0-9A-Za-z一二三四五六七八九十]*"
    r")(?:\s|$|[：:、.．])"
)


def decode_text(data: bytes, *, preserve_spacing: bool = False) -> str:
    """把 txt 字节解码成字符串。

    只支持 UTF-8（含 BOM）、UTF-16（带 BOM）和 GB18030；
    其它编码（如 Big5）目前会报 UNSUPPORTED_ENCODING，等遇到真实文件再补。
    """
    if not data:
        raise EmptyDocumentError()

    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        try:
            text = data.decode("utf-16")
        except UnicodeDecodeError as exc:
            raise UnsupportedEncodingError() from exc
        return _normalize_text(text, preserve_spacing=preserve_spacing)

    for encoding in _ENCODINGS:
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        return _normalize_text(text, preserve_spacing=preserve_spacing)

    raise UnsupportedEncodingError()


def text_to_blocks(text: str) -> tuple[Block, ...]:
    """把纯文本切成标题 / 段落块。

    段落按空行分；段落内部保留换行（诗歌的行不能被合并）。
    """
    blocks: list[Block] = []

    for paragraph in re.split(r"\n\s*\n", text):
        paragraph = paragraph.strip("\n")
        if not paragraph.strip():
            continue

        lines = paragraph.split("\n")
        first = lines[0].strip()

        if len(lines) > 1 and _is_heading(first):
            blocks.append(Block(kind="heading", text=first, level=1))
            rest = "\n".join(lines[1:]).strip("\n")
            if rest.strip():
                blocks.append(Block(kind="paragraph", text=rest))
        elif _is_heading(paragraph.strip()):
            blocks.append(
                Block(kind="heading", text=paragraph.strip(), level=1)
            )
        else:
            blocks.append(Block(kind="paragraph", text=paragraph))

    return tuple(blocks)


def _is_heading(line: str) -> bool:
    line = line.strip()
    if not line or len(line) > 40:
        return False
    return bool(_PLAIN_HEADING_RE.match(line))


def _normalize_text(text: str, *, preserve_spacing: bool) -> str:
    """统一换行、去掉行尾空白、压缩连续空行；顺便拦住二进制文件。"""
    if "\x00" in text:
        raise UnsupportedEncodingError("文件看起来是二进制，不是文本")

    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if preserve_spacing:
        if not text.strip():
            raise EmptyDocumentError()
        if not any(char.isprintable() and not char.isspace() for char in text):
            raise UnsupportedEncodingError()
        return text
    lines = [line.rstrip() for line in text.split("\n")]
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()

    if not text:
        raise EmptyDocumentError()

    # 解码“成功”但内容里几乎没有可读字符（比如二进制被当成 GB18030），
    # 也按编码错误处理，避免把垃圾送进切分和向量化。
    if not any(char.isprintable() for char in text):
        raise UnsupportedEncodingError()

    return text
