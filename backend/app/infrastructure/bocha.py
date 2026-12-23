"""Bounded public search. Never fetch result URLs or forward reading context."""

import asyncio
import re
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr


def clean(value, limit):
    if not isinstance(value, str):
        return ""
    return " ".join(
        value.replace("\x00", "").encode("utf8", "ignore").decode().split()
    )[:limit]


def results(payload):
    if not isinstance(payload, dict) or payload.get("code") != 200:
        raise ValueError("Search failed")
    data = payload.get("data")
    pages = data.get("webPages") if isinstance(data, dict) else None
    rows = pages.get("value") if isinstance(pages, dict) else None
    if not isinstance(rows, list):
        raise ValueError("Malformed search response")
    found = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = row.get("url")
        if (
            not isinstance(url, str)
            or len(url) > 800
            or re.search(r"[\s\\\x00-\x1f\x7f]", url)
        ):
            continue
        try:
            parts = urlsplit(url)
            url.encode("utf8")
            if (
                parts.scheme not in ("http", "https")
                or not parts.hostname
                or parts.username is not None
            ):
                continue
            _ = parts.port
        except ValueError:
            continue
        snippet = clean(row.get("summary"), 450) or clean(row.get("snippet"), 450)
        if snippet:
            found[url] = dict(
                url=url,
                title=clean(row.get("name"), 120) or parts.hostname,
                snippet=snippet,
            )
        if len(found) == 5:
            break
    return list(found.values())


class Bocha:
    def __init__(self, key: SecretStr, transport=None):
        self.key = key
        self.transport = transport

    async def __call__(self, query):
        try:
            async with (
                asyncio.timeout(8),
                httpx.AsyncClient(
                    transport=self.transport, trust_env=False, timeout=6
                ) as client,
            ):
                response = await client.post(
                    "https://api.bochaai.com/v1/web-search",
                    headers={
                        "Authorization": "Bearer " + self.key.get_secret_value().strip()
                    },
                    json={"query": query, "summary": True, "count": 5},
                )
                response.raise_for_status()
                return results(response.json())
        except (TimeoutError, httpx.HTTPError, ValueError, RecursionError):
            return None
