from typing import Protocol


class MarkdownParser(Protocol):
    """注册表依赖的最小能力：给 PDF 字节，返回 Markdown。"""

    async def parse_pdf(self, *, data: bytes, file_name: str) -> str:
        """提交 PDF 并等待 Markdown 结果。"""
        ...
