"""Keep cancelled tasks alive and observe any late exceptions."""

import asyncio

_detached: set[asyncio.Task] = set()


def _observe(task: asyncio.Task) -> None:
    _detached.discard(task)
    if not task.cancelled():
        task.exception()


def detach(task: asyncio.Task) -> None:
    if task.done():
        _observe(task)
    elif task not in _detached:
        _detached.add(task)
        task.add_done_callback(_observe)
