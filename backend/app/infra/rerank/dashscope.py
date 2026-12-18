"""DashScope 重排客户端（qwen3-rerank）。

支持两种接口形态，按 `RERANK_BASE_URL` 自动判断：

1. OpenAI 兼容（`.../compatible-api/v1`，用户当前 .env 用的就是这种）：
       POST {base}/reranks
       {"model": "qwen3-rerank", "query": "...", "documents": [...], "top_n": 5}

2. DashScope 原生（只给域名，或直接给 `/text-rerank` 完整地址）：
       POST {base}/api/v1/services/rerank/text-rerank/text-rerank
       {"model": "...", "input": {"query", "documents"},
        "parameters": {"top_n", "return_documents", "instruct"}}

两种返回都兼容：
    {"output": {"results": [{"index": 0, "relevance_score": 0.93}]}}
    {"results": [{"index": 0, "relevance_score": 0.93}]}

失败语义：抛 `RerankError`，调用方（检索编排）降级为 RRF 原顺序。
429 / 5xx / 网络错误按 `max_retries` 重试；其它 4xx（鉴权、参数错误）
重试也没用，直接失败。

限额（官方文档）：单次最多 500 篇、单篇 4000 token、整次 12 万 token。
本项目一次只送 20–30 个块，远低于上限；超限属于调用方 bug，直接报错。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from math import isfinite
from typing import Any

import httpx
from structlog import get_logger

from ai_read_harness.rag.ports import RerankError, RerankHit, RerankInputTooLarge

logger = get_logger(__name__)

_DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com"
_NATIVE_PATH = "/api/v1/services/rerank/text-rerank/text-rerank"

# 兼容接口的 base_url 以这些后缀结尾时，最终地址是 {base}/reranks。
_COMPATIBLE_SUFFIXES = ("/compatible-api/v1", "/compatible-api")

# 官方限制：单次最多 500 篇文档。
_MAX_DOCUMENTS = 500

# 这些状态码代表“服务端暂时不行”，重试有意义。
_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})


def _resolve_endpoint(base_url: str) -> tuple[str, bool]:
    """把配置里的 base_url 变成 (完整地址, 是否兼容接口)。

    允许的写法：
    - `https://dashscope.aliyuncs.com`：原生接口，自动补路径；
    - `https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/compatible-api/v1`：
      兼容接口，自动补 `/reranks`；
    - 已经是完整地址（以 `/text-rerank` 或 `/reranks` 结尾）则原样使用。
    """
    base = (base_url or "").strip().rstrip("/")
    if not base:
        raise ValueError("RERANK_BASE_URL 不能为空")

    if base.endswith("/reranks"):
        return base, True

    for suffix in _COMPATIBLE_SUFFIXES:
        if base.endswith(suffix):
            return base + "/reranks", True

    if base.endswith("/text-rerank"):
        return base, False

    return base + _NATIVE_PATH, False


class DashScopeReranker:
    """qwen3-rerank 的异步客户端。

    客户端只建一次、用完 `aclose()`：重排是问答热路径，每次请求都新建
    httpx 连接池会让延迟明显变差。
    """

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = _DEFAULT_BASE_URL,
        model: str = "qwen3-rerank",
        timeout: float = 5.0,
        max_retries: int = 1,
        instruct: str = "",
        backoff_seconds: float = 0.2,
        client: Any = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """参数：

        api_key：百炼 API Key（各地域不同）；
        base_url：域名或兼容接口地址，见 `_resolve_endpoint` 的说明；
        model：默认 qwen3-rerank；
        timeout：单次请求超时（秒）；
        max_retries：429/5xx/网络错误的重试次数，0 表示不重试；
        instruct：排序策略指令，必须用英文；空字符串表示用接口默认
            （问答检索策略）；原生接口把它放在 parameters 里，
            兼容接口放在顶层；
        backoff_seconds：重试退避基数（秒），测试里传 0 可跳过等待；
        client / transport：测试注入用，生产不传。
        """
        if not api_key:
            raise ValueError("RERANK_API_KEY 不能为空")
        if not model:
            raise ValueError("RERANK_MODEL 不能为空")
        if timeout <= 0:
            raise ValueError("RERANK_TIMEOUT_SECONDS 必须大于 0")
        if max_retries < 0:
            raise ValueError("RERANK_MAX_RETRIES 不能为负数")

        self._api_key = api_key
        self._model = model
        self._timeout = timeout
        self._max_retries = max_retries
        self._instruct = (instruct or "").strip()
        self._backoff = max(0.0, backoff_seconds)
        self._url, self._compatible = _resolve_endpoint(base_url)

        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(timeout),
            transport=transport,
        )

    async def aclose(self) -> None:
        """关闭自建连接池；注入的 client 由调用方负责。"""
        if self._owns_client:
            await self._client.aclose()

    async def rerank(
        self,
        *,
        query: str,
        documents: Sequence[str],
        top_n: int | None = None,
    ) -> list[RerankHit]:
        """对候选文档重新打分，返回分数从高到低的结果。"""
        text = (query or "").strip()
        if not text:
            raise ValueError("重排 query 不能为空")

        docs = list(documents)
        if not docs:
            # 没有候选就不用调接口；这不算失败，返回空列表让上层走原逻辑。
            return []
        if len(docs) > _MAX_DOCUMENTS:
            raise RerankInputTooLarge(
                f"重排文档数超过上限：{len(docs)} > {_MAX_DOCUMENTS}"
            )
        if top_n is not None and top_n < 1:
            raise ValueError("重排 top_n 必须 >= 1")

        if self._model == "qwen3-rerank" or self._model == "gte-rerank-v2":
            # Leave headroom for service framing. UTF-8 byte counts are a
            # conservative screening estimate, not provider token counts.
            query_bytes = len(text.encode("utf-8"))
            sizes = [len(doc.encode("utf-8")) for doc in docs]
            batch_budget = 110_000 if self._model == "qwen3-rerank" else 27_000
            if max(query_bytes, *sizes) > 3_800 or query_bytes * len(docs) + sum(sizes) > batch_budget:
                raise RerankInputTooLarge("重排输入超出保守批次预算")

        body = self._build_body(text, docs, top_n)

        started = time.perf_counter()
        payload = await self._post(body)
        hits = _hits_from_payload(payload, doc_count=len(docs))

        logger.debug(
            "rerank_completed",
            model=self._model,
            documents=len(docs),
            hits=len(hits),
            elapsed_ms=round((time.perf_counter() - started) * 1000, 1),
        )
        return hits

    def _build_body(
        self,
        query: str,
        documents: list[str],
        top_n: int | None,
    ) -> dict[str, Any]:
        """按接口形态拼请求体。"""
        if self._compatible:
            body: dict[str, Any] = {
                "model": self._model,
                "query": query,
                "documents": documents,
            }
            if top_n is not None:
                body["top_n"] = top_n
            if self._instruct:
                body["instruct"] = self._instruct
            return body

        parameters: dict[str, Any] = {"return_documents": False}
        if top_n is not None:
            parameters["top_n"] = top_n
        if self._instruct:
            parameters["instruct"] = self._instruct

        return {
            "model": self._model,
            "input": {"query": query, "documents": documents},
            "parameters": parameters,
        }

    async def _post(self, body: dict[str, Any]) -> Any:
        """带重试的 POST；成功返回解析后的 JSON。"""
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

        for attempt in range(self._max_retries + 1):
            try:
                response = await self._client.post(
                    self._url,
                    json=body,
                    headers=headers,
                )
            except httpx.HTTPError as exc:
                # 网络抖动 / 超时：退避后重试，最后一次失败才抛。
                if attempt < self._max_retries:
                    await asyncio.sleep(self._backoff * (2**attempt))
                    continue
                raise RerankError(f"重排请求失败：{exc}") from exc

            if response.status_code == 200:
                try:
                    return response.json()
                except ValueError as exc:
                    raise RerankError("重排响应不是合法 JSON") from exc

            detail = response.text[:200]
            if (
                response.status_code in _RETRYABLE_STATUSES
                and attempt < self._max_retries
            ):
                logger.warning(
                    "rerank_retrying",
                    status_code=response.status_code,
                    attempt=attempt + 1,
                )
                await asyncio.sleep(self._backoff * (2**attempt))
                continue

            raise RerankError(
                f"重排接口返回 HTTP {response.status_code}：{detail}"
            )

        # 循环正常结束只有一种可能：max_retries 为负数（构造时已拦截）。
        raise RerankError("重排请求失败：未知原因")


def _hits_from_payload(payload: Any, *, doc_count: int) -> list[RerankHit]:
    """从响应里取出结果并按分数降序。

    同时兼容两种结构：
    - DashScope 原生：`{"output": {"results": [...]}}`
    - OpenAI 兼容：`{"results": [...]}`
    """
    if not isinstance(payload, dict):
        raise RerankError("重排响应不是 JSON 对象")

    output = payload.get("output")
    container = output if isinstance(output, dict) else payload
    results = container.get("results")
    if not isinstance(results, list):
        raise RerankError("重排响应缺少 results")

    hits: list[RerankHit] = []
    seen: set[int] = set()
    for item in results:
        if not isinstance(item, dict):
            raise RerankError("重排结果项不是对象")
        index = item.get("index")
        try:
            score = float(item.get("relevance_score", item.get("score")))
        except (TypeError, ValueError, OverflowError) as exc:
            raise RerankError("重排结果缺少有效 relevance_score") from exc

        if not isfinite(score):
            raise RerankError("重排 relevance_score 必须为有限值")
        if type(index) is not int or not 0 <= index < doc_count:
            raise RerankError(f"重排结果 index 越界：{index}")
        if index in seen:
            # 同一篇文档出现两次说明服务端行为异常，直接失败交给上层降级。
            raise RerankError(f"重排结果 index 重复：{index}")
        seen.add(index)
        hits.append(RerankHit(index=index, score=score))

    hits.sort(key=lambda hit: hit.score, reverse=True)
    return hits
