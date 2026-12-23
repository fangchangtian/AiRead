"""Explicit business wiring. No implicit task types or demo Workflows."""

import asyncio
import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from ai_read_harness.assembly import postgres_runtime
from ai_read_harness.run.service import RunService
from ai_read_harness.scheduler import InProcessScheduler, SchedulerConfig
from ai_read_harness.storage.postgres import PostgresStore
from ai_read_harness.workflows import WorkflowResolver
from pydantic import SecretStr

from app.infrastructure.postgres.database import open_app_pool
from app.infrastructure.postgres.tasks import BusinessWriter, PostgresTaskRepository
from app.tasks.contracts import TaskDefinition
from app.tasks.dispatcher import TaskDispatcher
from app.tasks.service import TaskService
from app.books.service import Library
from app.reading.service import ReadingService

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TaskBindings:
    registry: WorkflowResolver
    definitions: Mapping[str, TaskDefinition]
    writers: Mapping[str, BusinessWriter] = field(default_factory=dict)
    scheduler: SchedulerConfig = field(default_factory=SchedulerConfig)
    admissions: Mapping[str, BusinessWriter] = field(default_factory=dict)
    notebook: object | None = None


@dataclass(frozen=True)
class TaskRuntime:
    tasks: TaskService
    runs: RunService
    wake: asyncio.Event
    poller: asyncio.Task[None]
    books: Library | None = None
    reading: ReadingService | None = None
    notebook: object | None = None
    pool: object | None = None


async def _poll(
    dispatcher: TaskDispatcher, wake: asyncio.Event, interval: float
) -> None:
    while True:
        wake.clear()
        try:
            await dispatcher.poll()
        except Exception as exc:
            logger.warning("Task scan deferred (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(wake.wait(), timeout=interval)
        except TimeoutError:
            pass


@asynccontextmanager
async def open_tasks(
    url: SecretStr,
    store: PostgresStore,
    bindings: TaskBindings | None,
    *,
    reading_factory=None,
    reading_model=None,
    web_search=None,
    guest_keys=None,
    site_budget=None,
    cloud_documents=False,
    embedding_key=None,
    mineru_token=None,
    guest_storage_mib=1024,
    low_memory=False,
) -> AsyncIterator[TaskRuntime]:
    from app.bootstrap.documents import providers

    async with open_app_pool(url) as pool, providers(
        cloud_documents, embedding_key=embedding_key, mineru_token=mineru_token
    ) as external:
        runtime = await postgres_runtime(store=store)
        books = None
        reading = None
        if bindings is None:
            from .books import bind_books

            books, reading, bindings = bind_books(
                pool,
                reading_factory=reading_factory,
                reading_model=reading_model,
                web_search=web_search,
                guest_keys=guest_keys,
                site_budget=site_budget,
                external=external,
                guest_storage_mib=guest_storage_mib,
                runtime=runtime,
            )
        if not bindings.definitions or set(bindings.writers) - set(
            bindings.definitions
        ):
            raise ValueError("Invalid task bindings")
        tasks = TaskService(
            repository=PostgresTaskRepository(
                pool, writers=bindings.writers, admissions=bindings.admissions
            ),
            definitions=bindings.definitions,
            registry=bindings.registry,
        )
        runs = RunService(runtime=runtime, registry=bindings.registry)
        dispatcher = TaskDispatcher(tasks=tasks, runs=runs)
        scheduler = InProcessScheduler(
            service=runs,
            config=SchedulerConfig(max_concurrency=1)
            if low_memory
            else bindings.scheduler,
        )
        wake = asyncio.Event()
        await scheduler.start()
        try:
            poller = asyncio.create_task(
                _poll(dispatcher, wake, bindings.scheduler.poll_interval_seconds),
                name="app-task-dispatcher",
            )
            try:
                yield TaskRuntime(
                    tasks, runs, wake, poller, books, reading, bindings.notebook, pool
                )
            finally:
                poller.cancel()
                await asyncio.gather(poller, return_exceptions=True)
        finally:
            await scheduler.stop()
