"""External effects and retry safety are independent declarations."""

from enum import StrEnum


class ToolEffect(StrEnum):
    PURE = "pure"
    READ_ONLY = "read_only"
    MUTATING = "mutating"
    UNKNOWN = "unknown"


class RetryPolicy(StrEnum):
    SAFE = "safe"
    IDEMPOTENT = "idempotent"
    VERIFY_FIRST = "verify_first"
    NEVER = "never"

    def permits_retry(self, *, verified_not_applied: bool = False) -> bool:
        return self in (self.SAFE, self.IDEMPOTENT) or (
            self is self.VERIFY_FIRST and verified_not_applied is True
        )
