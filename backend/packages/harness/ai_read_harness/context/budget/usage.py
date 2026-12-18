from dataclasses import dataclass

from ai_read_harness.models import ModelUsage, reported_token_total


def remaining_run_tokens(limit: int | None, reported_tokens: int) -> int | None:
    return None if limit is None else limit - reported_tokens


@dataclass(slots=True)
class TokenUsage:
    """Record provider usage for sequential model calls within one execution."""

    reported_tokens: int = 0
    unknown_calls: int = 0

    def record(self, usage: ModelUsage | None) -> int | None:
        total = reported_token_total(usage)
        if total is None:
            self.unknown_calls += 1
        else:
            self.reported_tokens += total
        return total
