"""Local execution observation, independent of authoritative Run termination."""

from typing import Literal

from pydantic import NonNegativeFloat, PositiveInt

from ai_read_harness.contracts import Contract, Identifier


class RunEvent(Contract):
    run_id: Identifier
    attempt: PositiveInt
    outcome: Literal["completed", "failed", "cancel_requested", "interrupted", "timed_out", "ownership_lost"]
    elapsed_ms: NonNegativeFloat
    error_code: str | None = None
