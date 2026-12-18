from collections.abc import Awaitable, Callable
from typing import Literal
from urllib.parse import urldefrag

import httpx
from pydantic import BaseModel, Field, HttpUrl, TypeAdapter, field_validator


class WebHit(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    url: HttpUrl
    text: str = Field(min_length=1, max_length=1000)

    @field_validator("url")
    @classmethod
    def _public_link(cls, url: HttpUrl) -> HttpUrl:
        if url.username is not None or url.password is not None:
            raise ValueError("A source URL must not contain credentials")
        return url


class WebSearchResult(BaseModel):
    status: Literal["found", "empty", "timeout", "rate_limited", "unavailable", "invalid_response"]
    hits: tuple[WebHit, ...] = ()


SearchWeb = Callable[[str], Awaitable[WebSearchResult]]
_URL = TypeAdapter(HttpUrl)


class TavilySearch:
    def __init__(self, client: httpx.AsyncClient, api_key: str, max_results: int) -> None:
        self._client = client
        self._api_key = api_key
        self._max_results = max_results

    async def search(self, query: str) -> WebSearchResult:
        try:
            response = await self._client.post(
                "https://api.tavily.com/search",
                headers={"Authorization": f"Bearer {self._api_key}"},
                json={"query": query, "search_depth": "basic", "max_results": self._max_results,
                      "include_answer": False, "include_raw_content": False},
                follow_redirects=False,
            )
            response.raise_for_status()
        except httpx.TimeoutException:
            return WebSearchResult(status="timeout")
        except httpx.HTTPStatusError as error:
            return WebSearchResult(status="rate_limited" if error.response.status_code == 429 else "unavailable")
        except httpx.RequestError:
            return WebSearchResult(status="unavailable")

        try:
            payload = response.json()
        except ValueError:
            return WebSearchResult(status="invalid_response")
        rows = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return WebSearchResult(status="invalid_response")
        hits = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            title, url, text = row.get("title"), row.get("url"), row.get("content")
            if not all(isinstance(value, str) for value in (title, url, text)):
                continue
            try:
                source_url = _URL.validate_python(urldefrag(url.strip()).url)
                hit = WebHit(title=title.strip()[:200], url=source_url, text=text.strip()[:1000])
            except ValueError:
                continue
            hits.setdefault(str(hit.url), hit)
            if len(hits) >= self._max_results:
                break
        if hits:
            return WebSearchResult(status="found", hits=tuple(hits.values()))
        return WebSearchResult(status="invalid_response" if rows else "empty")
