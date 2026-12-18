from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from uuid import UUID

import httpx
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg_pool import AsyncConnectionPool
from sqlalchemy.ext.asyncio import create_async_engine

from ai_read_harness.runtime.runner import RunRunner
from ai_read_harness.models import ModelAdapter
from app.bootstrap.registry import build_reading_runner
from app.bootstrap.retrieval import open_book_hybrid_retriever
from app.core.settings import settings
from app.core.exceptions import DependencyUnavailable
from app.core.logging import get_logger
from app.infra.checkpointer import open_checkpointer
from app.infra.database import check_database, close_database
from app.infra.database.session import AsyncSessionFactory, engine
from app.infra.llm.deepseek import DeepSeekModelAdapter, DeepSeekReadingChat
from app.infra.observability.langfuse import open_reading_tracing
from app.infra.queue import build_ingest_queue
from app.infra.queue.factory import ManagedIngestQueue
from app.infra.storage import build_object_storage
from app.infra.storage.factory import ManagedObjectStorage
from app.infra.web_search.tavily import SearchWeb, TavilySearch
from app.modules.reading.contracts import Generate, ReadingChat, Rewrite
from app.modules.reading.retrieval import HybridSearchUnavailable
from app.modules.reading.service import ReadingService
from app.modules.reading.state import ReadingCheckpoints
from app.modules.reading.workflows.grounded_qa import build_reading_callbacks
from app.modules.runs.repository import RunRepository

logger = get_logger(__name__)


@dataclass(frozen=True)
class ReadingRuntime:
    storage: ManagedObjectStorage
    queue: ManagedIngestQueue
    checkpointer: BaseCheckpointSaver
    chat: DeepSeekReadingChat | None
    reading: ReadingService
    runs: RunRepository
    runner: RunRunner
    config_version: str
    agent_model: ModelAdapter | None = None
    agent_graph_pool: AsyncConnectionPool | None = None
    search_web: SearchWeb | None = None


def bind_reading_callbacks(
    model: ReadingChat, service: ReadingService, user_id: str, session_id: UUID,
) -> tuple[Rewrite, Generate]:
    return build_reading_callbacks(
        model, partial(service.load_skill_config, user_id, session_id),
        memory=service.bind_memory(user_id, session_id) if settings.llm.reading_memory_enabled else None,
        shares=settings.llm.reading_context_shares,
        token_selection=settings.llm.reading_context_token_selection_enabled,
        max_total_tokens=settings.llm.reading_turn_max_tokens,
    )


async def unavailable_retrieval(user_id: str, book_id: str, query: str):
    raise HybridSearchUnavailable()


@asynccontextmanager
async def open_reading_runtime() -> AsyncIterator[ReadingRuntime]:
    async with AsyncExitStack() as resources:
        resources.push_async_callback(close_database)
        storage = build_object_storage(settings.storage)
        resources.push_async_callback(storage.aclose)
        queue = build_ingest_queue(settings.queue)
        resources.push_async_callback(queue.aclose)
        # Reading holds advisory locks across model calls and uses a separate pool.
        reading_locks = create_async_engine(
            engine.url, pool_size=4, max_overflow=0, pool_timeout=3, pool_pre_ping=True,
        )
        resources.push_async_callback(reading_locks.dispose)
        await check_database()
        checkpointer = await resources.enter_async_context(open_checkpointer())
        await storage.start()
        await queue.start()

        chat = retriever = agent_model = None
        agent_graph_pool = None
        search_web = None
        if settings.retrieval.qa_enabled:
            chat_http = await resources.enter_async_context(httpx.AsyncClient())
            chat = DeepSeekReadingChat(chat_http, settings.llm)
            if settings.llm.reading_agent_enabled:
                web = settings.web_search
                if web.enabled:
                    web_http = await resources.enter_async_context(httpx.AsyncClient(timeout=web.timeout_seconds))
                    search_web = TavilySearch(web_http, web.api_key.get_secret_value().strip(), web.max_results).search
                model_name = settings.llm.chat_model.strip()
                agent_model = DeepSeekModelAdapter(chat_http, settings.llm)
                capabilities = agent_model.capabilities(model_name)
                if capabilities.supports_tools is not True:
                    raise ValueError("READING_AGENT_ENABLED 需要已声明工具调用能力的模型")
                window = settings.llm.reading_context_window_tokens
                if window is not None:
                    if capabilities.context_window is not None:
                        window = min(capabilities.context_window, window)
                    profile = capabilities.model_copy(update={"context_window": window})
                    agent_model = DeepSeekModelAdapter(chat_http, settings.llm, profiles={model_name: profile})
                if settings.llm.reading_agent_backend == "langgraph":
                    if not isinstance(checkpointer, AsyncPostgresSaver) or not isinstance(
                        checkpointer.conn, AsyncConnectionPool,
                    ):
                        raise ValueError("READING_AGENT_BACKEND=langgraph 需要 PostgreSQL checkpoint 连接池")
                    agent_graph_pool = checkpointer.conn
            try:
                retriever = await resources.enter_async_context(open_book_hybrid_retriever(storage, queue))
            except (ValueError, DependencyUnavailable):
                logger.warning("reading_retrieval_configuration_unavailable")
        tracing = await resources.enter_async_context(open_reading_tracing(settings.langfuse))
        runner, config_version = build_reading_runner(settings, tracing=tracing)
        reading = ReadingService(
            AsyncSessionFactory, reading_locks, ReadingCheckpoints(checkpointer),
            storage=storage, queue=queue,
            retrieve=retriever.retrieve if retriever is not None else unavailable_retrieval,
            timeout_seconds=settings.runtime.turn_timeout_seconds,
            runner=runner, config_version=config_version,
            memory_maintenance_enabled=settings.llm.reading_memory_enabled,
        )
        dispatch = settings.run_dispatch
        external = dispatch.worker_mode == "external"
        runs = RunRepository(
            AsyncSessionFactory,
            max_attempts=dispatch.max_attempts if external else None,
            recovery_delay=timedelta(seconds=dispatch.recovery_delay_seconds if external else 0),
            dispatch_enabled=dispatch.queue_backend == "redis",
        )
        yield ReadingRuntime(
            storage, queue, checkpointer, chat, reading, runs, runner, config_version,
            agent_model=agent_model, agent_graph_pool=agent_graph_pool,
            search_web=search_web,
        )
