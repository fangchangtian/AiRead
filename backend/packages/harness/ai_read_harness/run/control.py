from typing import Protocol


class ExecutionControl(Protocol):
    """Bound to one attempt. Protected writes still require an atomic ownership check."""

    async def ensure_active(self) -> None:
        """Wait through uncertainty. Raise on cancellation, deadline or ownership loss."""
        ...
