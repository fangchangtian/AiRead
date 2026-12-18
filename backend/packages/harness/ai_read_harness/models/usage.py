from typing import Literal

from ai_read_harness.contracts import Contract, NonnegativeInt


class ModelUsage(Contract):
    """Actual provider-reported counts. Missing fields are unknown, including the total."""

    input_tokens: NonnegativeInt | None = None
    output_tokens: NonnegativeInt | None = None
    total_tokens: NonnegativeInt | None = None


class InputTokenCount(Contract):
    tokens: NonnegativeInt
    precision: Literal["exact", "estimated"]


def reported_token_total(usage: ModelUsage | None) -> int | None:
    if usage is None:
        return None
    if usage.total_tokens is not None:
        return usage.total_tokens
    if usage.input_tokens is not None and usage.output_tokens is not None:
        return usage.input_tokens + usage.output_tokens
    return None


