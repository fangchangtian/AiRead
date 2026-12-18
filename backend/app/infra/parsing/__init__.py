"""MinerU wiring for document processing."""

from ai_read_harness.rag.parsing.errors import PermanentParseError
from ai_read_harness.rag.parsing.ports import MarkdownParser
from ai_read_harness.rag.parsing.types import ParseOptions
from app.core.settings import RAGSettings
from app.infra.parsing.mineru import MinerUClient


def build_parse_options(rag: RAGSettings) -> ParseOptions:
    return ParseOptions(
        max_pages=rag.parse_max_pages,
        min_chars_per_page=rag.parse_min_chars_per_page,
        max_empty_page_ratio=rag.parse_max_empty_page_ratio,
        max_garbled_ratio=rag.parse_max_garbled_ratio,
    )


class MissingMinerUConfiguration:
    async def parse_pdf(self, *, data: bytes, file_name: str) -> str:
        raise PermanentParseError(
            "未配置 MINERU_TOKEN，无法调用 MinerU 兜底",
            code="MINERU_NOT_CONFIGURED",
        )


def build_mineru_client(rag: RAGSettings) -> MarkdownParser:
    if not rag.mineru_token:
        return MissingMinerUConfiguration()
    return MinerUClient(
        token=rag.mineru_token,
        base_url=rag.mineru_base_url,
        timeout=rag.mineru_timeout_seconds,
        poll_interval=rag.mineru_poll_interval_seconds,
        poll_timeout=rag.mineru_poll_timeout_seconds,
        language=rag.mineru_language,
    )
