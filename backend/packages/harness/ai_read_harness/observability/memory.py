"""Bounded, process-local observation history for one event loop."""

from collections import deque

from ai_read_harness.events.progress import ProgressEvent


class MemoryObserver:
    def __init__(self, *, capacity: int = 1024):
        if capacity < 1:
            raise ValueError("Expected positive event capacity")
        self._events: deque[ProgressEvent] = deque(maxlen=capacity)

    def observe(self, event: ProgressEvent) -> None:
        self._events.append(event)

    def events(self, run_id: str | None = None) -> tuple[ProgressEvent, ...]:
        return tuple(e for e in self._events if run_id is None or e.run_id == run_id)
