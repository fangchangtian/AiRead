"""DashScope 重排客户端测试：假 httpx client，不发真实请求。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.infra.rerank.dashscope import DashScopeReranker, RerankError
from app.infra.rerank.factory import build_reranker
from ai_read_harness.rag.ports import RerankInputTooLarge

_API = "https://dashscope.aliyuncs.com"
_COMPATIBLE_API = (
    "https://ws-test.cn-beijing.maas.aliyuncs.com/compatible-api/v1"
)


class _FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        payload: object = None,
        text: str = "",
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self) -> object:
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _FakeClient:
    def __init__(self, responses: list[object]) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []
        self.closed = False

    async def post(self, url: str, *, json: object, headers: dict) -> object:
        self.calls.append({"url": url, "json": json, "headers": headers})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def aclose(self) -> None:
        self.closed = True


def _native_ok(results: list[dict]) -> _FakeResponse:
    return _FakeResponse(200, {"output": {"results": results}})


def _hit(index: int, score: float) -> dict:
    return {"index": index, "relevance_score": score}


@pytest.mark.parametrize("documents", [
    ["文" * 1300], ["文" * 1000] * 38,
])
async def test_qwen3_input_budget_skips_network(documents):
    client = _FakeClient([])
    reranker = DashScopeReranker(api_key="k", client=client)
    with pytest.raises(RerankInputTooLarge):
        await reranker.rerank(query="问题", documents=documents)
    assert not client.calls


@pytest.mark.parametrize("result", [
    {"index": 0}, _hit(0, float("nan")), _hit(0.5, 1.0),
])
async def test_malformed_scores_and_indices_are_rejected(result):
    client = _FakeClient([_native_ok([result])])
    reranker = DashScopeReranker(api_key="k", client=client)
    with pytest.raises(RerankError):
        await reranker.rerank(query="问题", documents=["甲"])


async def test_native_request_shape_and_url():
    client = _FakeClient([_native_ok([_hit(0, 0.9)])])
    reranker = DashScopeReranker(api_key="k", base_url=_API, client=client)

    await reranker.rerank(query=" 什么是道 ", documents=["甲", "乙"], top_n=1)

    call = client.calls[0]
    assert call["url"] == (
        f"{_API}/api/v1/services/rerank/text-rerank/text-rerank"
    )
    assert call["json"] == {
        "model": "qwen3-rerank",
        "input": {"query": "什么是道", "documents": ["甲", "乙"]},
        "parameters": {"return_documents": False, "top_n": 1},
    }
    assert call["headers"]["Authorization"] == "Bearer k"


async def test_compatible_url_uses_flat_body():
    client = _FakeClient([_FakeResponse(200, {"results": [_hit(0, 0.8)]})])
    reranker = DashScopeReranker(
        api_key="k",
        base_url=_COMPATIBLE_API,
        client=client,
    )

    await reranker.rerank(query="q", documents=["a"], top_n=1)

    call = client.calls[0]
    assert call["url"] == f"{_COMPATIBLE_API}/reranks"
    assert call["json"] == {
        "model": "qwen3-rerank",
        "query": "q",
        "documents": ["a"],
        "top_n": 1,
    }


async def test_instruct_is_sent_in_parameters():
    client = _FakeClient([_native_ok([_hit(0, 0.5)])])
    reranker = DashScopeReranker(
        api_key="k",
        base_url=_API,
        instruct="Retrieve semantically similar text.",
        client=client,
    )

    await reranker.rerank(query="q", documents=["a"])

    parameters = client.calls[0]["json"]["parameters"]
    assert parameters["instruct"] == "Retrieve semantically similar text."
    assert "top_n" not in parameters


async def test_hits_are_sorted_by_score():
    client = _FakeClient(
        [_FakeResponse(200, {"results": [_hit(2, 0.2), _hit(0, 0.9), _hit(1, 0.5)]})]
    )
    reranker = DashScopeReranker(api_key="k", base_url=_API, client=client)

    hits = await reranker.rerank(query="q", documents=["a", "b", "c"])

    assert [(hit.index, hit.score) for hit in hits] == [
        (0, 0.9),
        (1, 0.5),
        (2, 0.2),
    ]


async def test_empty_documents_skips_http_call():
    client = _FakeClient([])
    reranker = DashScopeReranker(api_key="k", base_url=_API, client=client)

    assert await reranker.rerank(query="q", documents=[]) == []
    assert client.calls == []


async def test_retries_on_429_then_succeeds():
    client = _FakeClient(
        [
            _FakeResponse(429, text="rate limited"),
            _native_ok([_hit(0, 0.7)]),
        ]
    )
    reranker = DashScopeReranker(
        api_key="k",
        base_url=_API,
        max_retries=1,
        backoff_seconds=0.0,
        client=client,
    )

    hits = await reranker.rerank(query="q", documents=["a"])

    assert [hit.index for hit in hits] == [0]
    assert len(client.calls) == 2


async def test_auth_error_raises_without_retry():
    client = _FakeClient([_FakeResponse(401, text="bad key")])
    reranker = DashScopeReranker(
        api_key="k",
        base_url=_API,
        max_retries=2,
        backoff_seconds=0.0,
        client=client,
    )

    with pytest.raises(RerankError, match="401"):
        await reranker.rerank(query="q", documents=["a"])

    assert len(client.calls) == 1


async def test_missing_results_raises():
    client = _FakeClient([_FakeResponse(200, {"output": {}})])
    reranker = DashScopeReranker(api_key="k", base_url=_API, client=client)

    with pytest.raises(RerankError, match="results"):
        await reranker.rerank(query="q", documents=["a"])


async def test_duplicate_index_raises():
    client = _FakeClient([_native_ok([_hit(0, 0.9), _hit(0, 0.5)])])
    reranker = DashScopeReranker(api_key="k", base_url=_API, client=client)

    with pytest.raises(RerankError, match="重复"):
        await reranker.rerank(query="q", documents=["a"])


async def test_empty_query_raises_before_request():
    client = _FakeClient([])
    reranker = DashScopeReranker(api_key="k", base_url=_API, client=client)

    with pytest.raises(ValueError, match="query"):
        await reranker.rerank(query="  ", documents=["a"])


def test_constructor_requires_api_key():
    with pytest.raises(ValueError, match="RERANK_API_KEY"):
        DashScopeReranker(api_key="")


def test_constructor_rejects_bad_timeout_and_retries():
    with pytest.raises(ValueError, match="TIMEOUT"):
        DashScopeReranker(api_key="k", timeout=0)
    with pytest.raises(ValueError, match="RETRIES"):
        DashScopeReranker(api_key="k", max_retries=-1)


def test_factory_returns_none_when_disabled():
    cfg = SimpleNamespace(provider="none")

    assert build_reranker(cfg) is None


def test_factory_builds_dashscope_client():
    cfg = SimpleNamespace(
        provider="dashscope",
        api_key="k",
        base_url=_COMPATIBLE_API,
        model="qwen3-rerank",
        timeout_seconds=3.0,
        max_retries=0,
        instruct="",
    )

    reranker = build_reranker(cfg)

    assert isinstance(reranker, DashScopeReranker)


def test_factory_requires_api_key_for_dashscope():
    cfg = SimpleNamespace(provider="dashscope", api_key="")

    with pytest.raises(ValueError, match="RERANK_API_KEY"):
        build_reranker(cfg)


def test_factory_rejects_unknown_provider():
    cfg = SimpleNamespace(provider="cohere")

    with pytest.raises(ValueError, match="RERANK_PROVIDER"):
        build_reranker(cfg)
