"""Default composition for an independent, single-loop service."""

from typing import TYPE_CHECKING

from .runtime import Runtime
from .storage.memory import InMemoryRunRepository, MemoryStore

if TYPE_CHECKING:
    from .storage.postgres import PostgresStore


def memory_runtime() -> Runtime:
    return Runtime(repository=InMemoryRunRepository(MemoryStore()))


async def postgres_runtime(*, store: "PostgresStore") -> Runtime:
    """Check migrations before admission. The host owns the store lifetime."""
    from .storage.postgres import PostgresRunRepository

    await store.check_compatibility()
    return Runtime(repository=PostgresRunRepository(store))
