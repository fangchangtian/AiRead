from pydantic import PositiveInt

from ai_read_harness.contracts import Contract, Identifier

from . import deadline as clock


class RunContext(Contract):
    """One attempt in this clock domain. Rebuild on takeover."""

    run_id: Identifier
    attempt: PositiveInt
    deadline: float | None

    def remaining_seconds(self, *, now: float) -> float | None:
        return clock.remaining_seconds(deadline=self.deadline, now=now)

    def is_expired(self, *, now: float) -> bool:
        return clock.is_expired(deadline=self.deadline, now=now)
