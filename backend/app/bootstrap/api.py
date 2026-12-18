import asyncio
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI

from app.bootstrap.reading import open_reading_runtime
from app.bootstrap.run_worker import build_reading_worker
from app.core.settings import settings
from app.core.logging import get_logger
from app.modules.runs.worker import stop_run_worker

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("api_starting", app_name=settings.app.name)

    if settings.storage.backend.strip().lower() == "memory":
        logger.warning("api_memory_storage_enabled")
    if settings.queue.backend.strip().lower() == "memory":
        logger.warning("api_memory_queue_enabled")

    async with open_reading_runtime() as runtime, AsyncExitStack() as resources:
        resources_by_name = {
            "object_storage": runtime.storage,
            "ingest_queue": runtime.queue,
            "checkpointer": runtime.checkpointer,
            "reading_service": runtime.reading,
            "run_repository": runtime.runs,
            "run_config_version": runtime.config_version,
        }
        if runtime.chat is not None:
            resources_by_name["reading_chat"] = runtime.chat
            if settings.run_dispatch.worker_mode == "embedded":
                worker = build_reading_worker(runtime)
                task = asyncio.create_task(worker.serve(), name="reading-run-worker")
                resources.push_async_callback(stop_run_worker, task)
        for name, resource in resources_by_name.items():
            setattr(app.state, name, resource)
            resources.callback(delattr, app.state, name)
        yield
