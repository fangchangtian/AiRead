"""Explicit opt-in, independent of the site's DeepSeek credentials."""

from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from pydantic import SecretStr

from app.books.indexing import SearchIndex
from app.infrastructure.documents import DashScope, MinerU


def _credential(name):
    value = (Path("/run/secrets") / name).read_text(encoding="ascii").strip()
    if not value or any(ch.isspace() for ch in value):
        raise ValueError("Missing document provider credential")
    return SecretStr(value)


@asynccontextmanager
async def providers(enabled):
    if not enabled:
        yield None
        return
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
        embedder = DashScope(client, _credential("embedding_key"))
        ocr = MinerU(client, _credential("mineru_token"))
        yield (
            SearchIndex(embedder=embedder, model="dashscope-text-embedding-v3-1024"),
            ocr,
        )
