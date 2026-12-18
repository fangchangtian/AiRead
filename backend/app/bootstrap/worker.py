"""装配图书导入 Worker，管理进程内共享资源。"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack

import httpx
from pymilvus import MilvusClient

from app.core.settings import APP_ROOT, settings
from app.infra.database.session import (
    AsyncSessionFactory,
    check_database,
    close_database,
    engine,
)
from app.infra.embedding.dashscope import DashScopeEmbedder
from app.infra.parsing import build_mineru_client, build_parse_options
from app.infra.queue import build_ingest_queue
from app.infra.queue.stream_consumer import RedisStreamConsumer
from app.infra.storage import build_object_storage
from app.infra.vector.milvus import MilvusChunkIndex, initialize_chunk_collection
from app.modules.books.worker import BookIngestHandler
from app.worker.loop import WorkerLoop


async def run_worker() -> None:
    if settings.queue.backend.strip().lower() != "redis":
        raise ValueError("独立 Worker 需要 QUEUE_BACKEND=redis")
    if settings.storage.backend.strip().lower() == "memory":
        raise ValueError("独立 Worker 需要与 API 共用对象存储，不能使用 memory")
    embedding = settings.embedding
    if embedding.provider.strip().lower() != "dashscope":
        raise ValueError(f"不支持的 embedding provider: {embedding.provider}")
    if not embedding.api_key.strip():
        raise ValueError("正文向量入库需要配置 EMBEDDING_API_KEY")

    storage = build_object_storage(settings.storage)
    queue = build_ingest_queue(settings.queue)
    parse_options = build_parse_options(settings.rag)
    mineru = build_mineru_client(settings.rag)
    consumer = RedisStreamConsumer(
        redis_url=settings.queue.redis_url,
        stream=settings.queue.stream,
        group=settings.queue.group,
        consumer_name=settings.worker.consumer_name,
    )
    async with AsyncExitStack() as resources:
        resources.push_async_callback(close_database)
        resources.push_async_callback(storage.aclose)
        resources.push_async_callback(queue.aclose)
        resources.push_async_callback(consumer.aclose)
        await check_database()
        vector = settings.vector
        milvus = await asyncio.to_thread(
            MilvusClient, uri=vector.uri, token=vector.token, db_name=vector.db_name, timeout=10
        )
        resources.push_async_callback(asyncio.to_thread, milvus.close)
        await asyncio.to_thread(initialize_chunk_collection, milvus, vector, embedding.dimension)
        index = MilvusChunkIndex(milvus, vector.chunk_collection)
        await storage.start()
        await consumer.start()
        client = await resources.enter_async_context(httpx.AsyncClient())
        embedder = DashScopeEmbedder(client, embedding)

        handler = BookIngestHandler(
            engine=engine,
            sessions=AsyncSessionFactory,
            storage=storage,
            queue=queue,
            parse_options=parse_options,
            chunk_settings=settings.chunk,
            mineru_client=mineru,
            parsed_text_dir=APP_ROOT.parent / settings.worker.parsed_text_dir,
            embedder=embedder,
            index=index,
            batch_size=embedding.batch_size,
            max_attempts=settings.worker.max_attempts,
        )
        loop = WorkerLoop(
            consumer,
            handler,
            block_ms=settings.worker.block_ms,
            batch_size=settings.worker.batch_size,
            claim_idle_ms=settings.worker.claim_idle_ms,
        )
        await loop.run_forever()
