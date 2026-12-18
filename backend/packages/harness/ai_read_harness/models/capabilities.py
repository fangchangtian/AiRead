from pydantic import PositiveInt

from ai_read_harness.contracts import Contract


class ModelCapabilities(Contract):
    context_window: PositiveInt | None = None
    supports_tools: bool | None = None
    max_output_tokens: PositiveInt | None = None
    supports_streaming: bool | None = None
