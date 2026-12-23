"""Run explicitly on the deployment database, never at import."""

import asyncio
from app.config import Settings
from app.infrastructure.postgres.database import migrate_app
from ai_read_harness.storage.postgres import PostgresStore


async def migrate(url):
    if url is None:
        raise ValueError("APP_DATABASE_URL required")
    async with PostgresStore.connect(url.get_secret_value()) as store:
        await store.migrate()
    await migrate_app(url)


if __name__ == "__main__":
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(migrate(Settings().app_database_url))
