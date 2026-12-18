"""DashScope's OpenAI-compatible text embeddings."""

import asyncio
import math
from collections.abc import Sequence

import httpx

from ai_read_harness.exceptions import ModelError
from app.core.settings import EmbeddingSettings


class EmbeddingError(ModelError, RuntimeError):
    code = "EMBEDDING_FAILED"

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


class DashScopeEmbedder:
    def __init__(self, client: httpx.AsyncClient, settings: EmbeddingSettings) -> None:
        self._client = client
        self._settings = settings

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        settings = self._settings
        vectors: list[list[float]] = []
        for start in range(0, len(texts), settings.batch_size):
            batch = list(texts[start : start + settings.batch_size])
            vectors.extend(await self._embed_batch(batch))
        return vectors

    async def _embed_batch(self, texts: list[str]) -> list[list[float]]:
        settings = self._settings
        for attempt in range(settings.max_retries + 1):
            try:
                response = await self._client.post(
                    settings.base_url.rstrip("/") + "/embeddings",
                    headers={"Authorization": f"Bearer {settings.api_key}"},
                    json={
                        "model": settings.model,
                        "input": texts,
                        "dimensions": settings.dimension,
                        "encoding_format": "float",
                    },
                    timeout=settings.timeout_seconds,
                )
                response.raise_for_status()
            except httpx.HTTPStatusError as error:
                status = error.response.status_code
                if status != 429 and status < 500:
                    raise EmbeddingError(
                        f"Embedding service returned HTTP {status}"
                    ) from None
            except httpx.RequestError:
                pass
            else:
                return self._read_vectors(response, len(texts))
            if attempt < settings.max_retries:
                await asyncio.sleep(min(0.5 * 2 ** min(attempt, 4), 8.0))
        raise EmbeddingError("Embedding service unavailable after retries", retryable=True)

    def _read_vectors(self, response: httpx.Response, count: int) -> list[list[float]]:
        try:
            rows = sorted(response.json()["data"], key=lambda row: row["index"])
            if [row["index"] for row in rows] != list(range(count)):
                raise ValueError("Invalid indices")
            vectors = [[float(value) for value in row["embedding"]] for row in rows]
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            raise EmbeddingError(
                "Embedding service returned an invalid response"
            ) from error
        if any(
            len(vector) != self._settings.dimension
            or not all(math.isfinite(value) for value in vector)
            or not any(vector)
            for vector in vectors
        ):
            raise EmbeddingError("Embedding service returned invalid vectors")
        return vectors
