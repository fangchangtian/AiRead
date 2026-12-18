"""重排实现（app/infra/rerank）。

对外只暴露工厂和异常：
- `build_reranker(settings.rerank)`：按配置返回实现或 None；
- `DashScopeReranker` / `RerankError`：联调、测试时可能直接用到。
"""

from app.infra.rerank.dashscope import DashScopeReranker, RerankError
from app.infra.rerank.factory import build_reranker

__all__ = [
    "DashScopeReranker",
    "RerankError",
    "build_reranker",
]
