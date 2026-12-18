"""Markdown 转结构块：文本 md 和 MinerU 的输出共用这一份逻辑。

为什么单独一个文件？
MinerU 返回的就是 Markdown；`.md` 文件本身也是 Markdown。两处用同一套
解析，标题、表格、代码块的行为才一致，不用写两遍。

这一层不追求完整的 Markdown 语义（不处理加粗、链接嵌套等），
只把“切分需要的东西”抽出来：标题层级、段落、表格、代码、引用、图片。
"""

from __future__ import annotations

import re

from ai_read_harness.rag.parsing.types import Block

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
_IMAGE_RE = re.compile(r"^!\[(?P<alt>[^\]]*)\]\((?P<src>[^)]+)\)\s*$")
_HTML_TABLE_END_RE = re.compile(r"</table\s*>", re.IGNORECASE)


def markdown_to_blocks(
    markdown: str,
    *,
    page: int | None = None,
) -> tuple[Block, ...]:
    """把 Markdown 文本解析成 Block 序列。

    `page` 只用于 MinerU 的结果（它目前不提供逐块页码），
    纯 md 文件传 None。
    """
    blocks: list[Block] = []
    paragraph: list[str] = []
    lines = markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")

    def flush() -> None:
        if not paragraph:
            return
        text = "\n".join(line.rstrip() for line in paragraph).strip()
        if text:
            blocks.append(Block(kind="paragraph", text=text, page=page))
        paragraph.clear()

    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()

        if not stripped:
            flush()
            index += 1
            continue

        # 代码块：``` 开始，遇到下一个 ``` 结束；没闭合也照样收下。
        if stripped.startswith("```"):
            flush()
            lang = stripped[3:].strip()
            index += 1
            code: list[str] = []
            while index < len(lines) and not lines[index].strip().startswith(
                "```"
            ):
                code.append(lines[index])
                index += 1
            index += 1  # 吃掉闭合的 ```
            blocks.append(
                Block(
                    kind="code",
                    text="\n".join(code).strip("\n"),
                    page=page,
                    meta={"lang": lang},
                )
            )
            continue

        heading = _HEADING_RE.match(stripped)
        if heading:
            flush()
            blocks.append(
                Block(
                    kind="heading",
                    text=heading.group(2),
                    level=len(heading.group(1)),
                    page=page,
                )
            )
            index += 1
            continue

        image = _IMAGE_RE.match(stripped)
        if image:
            flush()
            blocks.append(
                Block(
                    kind="image",
                    text=image.group("alt"),
                    page=page,
                    meta={"src": image.group("src")},
                )
            )
            index += 1
            continue

        # Markdown 表格：连续以 | 开头的行。
        if stripped.startswith("|"):
            flush()
            table: list[str] = []
            while index < len(lines) and lines[index].strip().startswith("|"):
                table.append(lines[index].strip())
                index += 1
            blocks.append(
                Block(
                    kind="table",
                    text="\n".join(table),
                    page=page,
                    meta={"format": "markdown"},
                )
            )
            continue

        # HTML 表格（MinerU 的表格常是 HTML）：从 <table> 收到 </table>。
        if stripped.lower().startswith("<table"):
            flush()
            table = []
            while index < len(lines):
                table.append(lines[index])
                if _HTML_TABLE_END_RE.search(lines[index]):
                    index += 1
                    break
                index += 1
            blocks.append(
                Block(
                    kind="table",
                    text="\n".join(table).strip(),
                    page=page,
                    meta={"format": "html"},
                )
            )
            continue

        # 引用：连续的 > 开头的行。
        if stripped.startswith(">"):
            flush()
            quote: list[str] = []
            while index < len(lines) and lines[index].strip().startswith(">"):
                quote.append(re.sub(r"^\s*>+\s?", "", lines[index]))
                index += 1
            blocks.append(
                Block(kind="quote", text="\n".join(quote).strip(), page=page)
            )
            continue

        paragraph.append(line)
        index += 1

    flush()
    return tuple(blocks)
