"""Explicit opt-in, independent of the site's DeepSeek credentials."""

from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from pydantic import SecretStr

from app.books.indexing import SearchIndex
from app.infrastructure.documents import DashScope, MinerU


def _credential(name, configured=None):
    path = Path("/run/secrets") / name
    if path.is_file():
        value = path.read_text(encoding="ascii").strip()
    elif configured is not None:
        value = configured.get_secret_value().strip()
    else:
        value = ""
    if not value or any(ch.isspace() for ch in value):
        raise ValueError("Missing document provider credential")
    return SecretStr(value)


@asynccontextmanager
async def providers(enabled, *, embedding_key=None, mineru_token=None):
    if not enabled:
        yield None
        return
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
        embedder = DashScope(client, _credential("embedding_key", embedding_key))
        ocr = MinerU(client, _credential("mineru_token", mineru_token))
        yield (
            SearchIndex(embedder=embedder, model="dashscope-text-embedding-v3-1024"),
            ocr,
        )
