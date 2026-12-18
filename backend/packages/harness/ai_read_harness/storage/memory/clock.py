import asyncio
from datetime import UTC, datetime, timedelta
from typing import Protocol


class MemoryClock(Protocol):
    def now(self) -> datetime: ...


class SystemMemoryClock:
    """Anchor once on first use so construction outside the loop is supported."""

    def __init__(self) -> None:
        self._anchor: tuple[datetime, float] | None = None

    def now(self) -> datetime:
        tick = asyncio.get_running_loop().time()
        if self._anchor is None:
            self._anchor = datetime.now(UTC), tick
        origin, start = self._anchor
        return origin + timedelta(microseconds=int((tick - start) * 1_000_000))
