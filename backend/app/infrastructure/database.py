"""Open the Harness store without migrating the configured database."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from ai_read_harness.storage.postgres import PostgresStore
from pydantic import SecretStr


@asynccontextmanager
async def open_database(url: SecretStr) -> AsyncIterator[PostgresStore]:
    async with PostgresStore.connect(url.get_secret_value()) as store:
        await store.check_compatibility()
        yield store
