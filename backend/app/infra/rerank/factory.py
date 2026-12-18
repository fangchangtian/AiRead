"""重排工厂：把配置翻译成具体实现。

和 storage / queue 的工厂一样，这里是 infra 层唯一知道“供应商名字”的地方；
检索编排只认 `ai_read_harness.rag.ports.Reranker`。

provider 取值：
- `none`（默认）：不重排，检索直接用 RRF 顺序；
- `dashscope`：阿里云百炼 qwen3-rerank。
"""

from __future__ import annotations

from app.core.settings import RerankSettings
from app.infra.rerank.dashscope import DashScopeReranker

_DEFAULT_MODEL = "qwen3-rerank"
_DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com"

# 同一家供应商的几种叫法，避免用户写 qwen 就报“未知 provider”。
_DASHSCOPE_ALIASES = frozenset({"dashscope", "qwen", "qwen3"})
_DISABLED_ALIASES = frozenset({"", "none", "disabled", "off"})


def build_reranker(cfg: RerankSettings) -> DashScopeReranker | None:
    """按 `RERANK_PROVIDER` 创建重排实现；返回 None 表示不重排。"""
    provider = (cfg.provider or "").strip().lower()

    if provider in _DISABLED_ALIASES:
        return None

    if provider in _DASHSCOPE_ALIASES:
        if not cfg.api_key:
            raise ValueError(
                "RERANK_PROVIDER=dashscope 时必须提供 RERANK_API_KEY"
            )

        return DashScopeReranker(
            api_key=cfg.api_key,
            base_url=cfg.base_url or _DEFAULT_BASE_URL,
            model=cfg.model or _DEFAULT_MODEL,
            timeout=cfg.timeout_seconds,
            max_retries=cfg.max_retries,
            instruct=cfg.instruct,
        )

    raise ValueError(
        f"未知的 RERANK_PROVIDER={cfg.provider!r}，可选值：none / dashscope"
    )
