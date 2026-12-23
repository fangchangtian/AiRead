"""解析阶段的统一中间表示（IR）。

三条解析路径（PyMuPDF 轻量抽取、MinerU、纯文本直读）都输出同一个
`ParsedDocument`，下游切分只认 `Block`，不关心原文是 PDF 还是 txt。

为什么不用 Markdown 字符串当统一格式？
- 切分需要页码、标题层级，字符串里没有这些信息；
- 文学文本里 `#`、`*` 是普通字符，转 Markdown 会丢内容；
- 换解析器时，下游不用跟着改。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from ai_read_harness.rag.parsing.quality import QualityReport

BlockKind = Literal[
    "heading",
    "paragraph",
    "table",
    "code",
    "quote",
    "image",
]


@dataclass(frozen=True, slots=True)
class Block:
    """文档里的一个结构块（标题 / 段落 / 表格 / 代码 / 引用 / 图片）。

    `level` 只对标题有意义（1 是一级标题）；`page` 是 1-based 页码，
    纯文本没有页码时为 None；`meta` 放解析器特有的附加信息（如图片来源）。
    """

    kind: BlockKind
    text: str
    level: int = 0
    page: int | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    # Offset in the page's normalized blocks joined with two newlines.
    page_char_start: int | None = None
    source_start: int | None = None


@dataclass(frozen=True, slots=True)
class ParsedDocument:
    """一次解析的完整结果。"""

    blocks: tuple[Block, ...]
    # 实际用了哪个解析器：pymupdf / mineru / text / markdown。
    parser: str
    page_count: int | None = None
    quality: QualityReport | None = None
    source_text: str | None = None


@dataclass(frozen=True, slots=True)
class ParseInput:
    """worker 交给解析层的输入。

    data 是对象存储里读出来的原始字节；解析层不碰存储和数据库，
    这样单测里不用起 MinIO、不用连 PostgreSQL。
    """

    book_id: str
    file_name: str
    file_mime: str
    data: bytes


@dataclass(frozen=True, slots=True)
class ParseOptions:
    max_pages: int = 2000
    min_chars_per_page: int = 20
    max_empty_page_ratio: float = 0.5
    max_garbled_ratio: float = 0.05
