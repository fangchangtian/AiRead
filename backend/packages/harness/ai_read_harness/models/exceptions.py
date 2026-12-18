"""Generation errors. Embedding and reranking share the broader ModelError base."""

from ai_read_harness.exceptions import ModelError


class InvalidModelRequest(ModelError):
    code = "MODEL_INVALID_REQUEST"


class InvalidModelOutput(ModelError):
    code = "MODEL_INVALID_OUTPUT"


class InvalidToolArguments(InvalidModelOutput):
    code = "MODEL_INVALID_TOOL_ARGUMENTS"


class LLMConnectionError(ModelError):
    code = "LLM_CONNECTION_FAILED"


class LLMTimeoutError(ModelError):
    code = "LLM_TIMEOUT"


class LLMRateLimitError(ModelError):
    code = "LLM_RATE_LIMITED"

    def __init__(self, *, retry_after_seconds: float | None = None) -> None:
        super().__init__(self.code)
        self.retry_after_seconds = retry_after_seconds


class ModelCapabilityError(InvalidModelRequest):
    """The selected model cannot handle the requested feature."""


class ModelAuthenticationError(ModelError):
    """The provider denied authentication or access."""


class ModelServiceError(ModelError):
    """The provider returned a server error."""
