"""Best-effort, synchronous observation on the Runtime event loop."""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import Context, ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from time import perf_counter
from typing import Protocol

from ai_read_harness.events.progress import EventType, ProgressEvent


class Observer(Protocol):
    def observe(self, event: ProgressEvent) -> None:
        """Return promptly. Do not perform blocking I/O or schedule Run work."""
        ...


@dataclass(slots=True)
class _Stream:
    run_id: str
    attempt: int
    observers: tuple[Observer, ...]
    sequence: int = 0


_current: ContextVar[_Stream | None] = ContextVar("attempt_events", default=None)
_step: ContextVar[int | None] = ContextVar("model_step", default=None)


@contextmanager
def attempt_scope(
    run_id: str, attempt: int, observers: tuple[Observer, ...]
) -> Iterator[None]:
    # Nested Runs must not publish into a parent's stream, even when disabled.
    stream = _Stream(run_id, attempt, observers)
    token = _current.set(stream)
    step = _step.set(None)
    try:
        yield
    finally:
        stream.observers = ()  # Detached children inherit the same stream.
        _step.reset(step)
        _current.reset(token)


@contextmanager
def model_step(step: int) -> Iterator[None]:
    token = _step.set(step)
    try:
        yield
    finally:
        _step.reset(token)


def emit(event_type: EventType, *, started: float | None = None, **fields) -> None:
    stream = _current.get()
    if not stream or not stream.observers:
        return
    try:
        stream.sequence += 1
        if event_type.startswith("model_"):
            fields.setdefault("step", _step.get())
        event = ProgressEvent(
            run_id=stream.run_id,
            attempt=stream.attempt,
            sequence=stream.sequence,
            occurred_at=datetime.now(UTC),
            event_type=event_type,
            elapsed_ms=None
            if started is None
            else round((perf_counter() - started) * 1000, 3),
            **fields,
        )
    except Exception:
        return
    for observer in stream.observers:
        try:
            # Do not propagate Workflow capabilities or ambient logging fields.
            Context().run(observer.observe, event.model_copy())
        except (Exception, asyncio.CancelledError):
            # Synchronous callback only. Runtime task cancellation is never awaited here.
            continue
