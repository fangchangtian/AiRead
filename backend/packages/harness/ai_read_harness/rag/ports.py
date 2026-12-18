"""RAG 层的端口（Protocol）：只声明能力，不绑定具体实现。

Harness 的检索编排通过这些协议接收宿主注入的适配器。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from ai_read_harness.exceptions import ModelError

MAX_VECTOR_CANDIDATES = 100


class RerankError(ModelError, RuntimeError):
    """The reranker failed to produce a usable provider response."""


class RerankInputTooLarge(ValueError):
    """The configured reranker cannot score this batch within its input limit."""


@dataclass(frozen=True, slots=True)
class RerankHit:
    """一条重排结果。

    `index` 是它在调用方传入的 `documents` 里的下标，不是数据库 id：
    重排只负责“谁更相关”，映射回 chunk_id 由检索层做。
    """

    index: int
    score: float


class Embedder(Protocol):
    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """Return vectors in the input order."""
        ...


@dataclass(frozen=True, slots=True)
class VectorHit:
    ord: int
    score: float


class ChunkVectorSearch(Protocol):
    async def search(
        self, book_id: str, vector: Sequence[float], *, limit: int
    ) -> list[VectorHit]:
        """Return results in the index's ranking order."""
        ...


class Reranker(Protocol):
    """重排端口：给查询和候选文档，返回按相关性降到低的顺序。"""

    async def rerank(
        self,
        *,
        query: str,
        documents: Sequence[str],
        top_n: int | None = None,
    ) -> list[RerankHit]:
        """对候选文档重新打分。

        约定：
        - 失败应抛异常，由调用方降级为原顺序，不能返回“假装成功”的空列表；
        - `top_n` 为空表示返回全部候选。
        """
        ...
