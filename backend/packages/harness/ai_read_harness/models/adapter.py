from collections.abc import Callable
from typing import Protocol

from .capabilities import ModelCapabilities
from .requests import ModelRequest
from .responses import ModelResponse
from .settings import ModelBehavior
from .usage import InputTokenCount


class ModelAdapter(Protocol):
    @property
    def behavior(self) -> ModelBehavior: ...

    def capabilities(self, model: str) -> ModelCapabilities: ...

    def count_input_tokens(self, request: ModelRequest) -> InputTokenCount: ...

    async def invoke(
        self,
        request: ModelRequest,
        *,
        timeout_seconds: float,
        on_text: Callable[[str], None] | None = None,
    ) -> ModelResponse:
        """Return one complete response. A callback requests streaming, with no automatic retry or fallback."""
        ...
