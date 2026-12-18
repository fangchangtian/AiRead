"""Limit coordinator waits even when a coroutine suppresses cancellation."""

import asyncio
from collections.abc import Coroutine
from typing import Any, TypeVar

from ai_read_harness._tasks import detach

T = TypeVar("T")


class WaitExpired(TimeoutError):
    """The local wait elapsed, independently of the operation's own errors."""


def remaining(deadline: float) -> float:
    return max(0.0, deadline - asyncio.get_running_loop().time())


async def bounded(operation: Coroutine[Any, Any, T], deadline: float) -> T:
    if not remaining(deadline):
        operation.close()
        raise WaitExpired()
    task = asyncio.create_task(operation)
    try:
        done, _ = await asyncio.wait({task}, timeout=remaining(deadline))
        if not done:
            raise WaitExpired()
        return task.result()
    finally:
        if not task.done():
            task.cancel()
        detach(task)


async def drain(tasks: set[asyncio.Task], deadline: float) -> None:
    if not tasks:
        return
    for task in tasks:
        if not task.done() and not task.cancelling():
            task.cancel()
    try:
        await asyncio.wait(tasks, timeout=remaining(deadline))
    finally:
        for task in tasks:
            detach(task)
