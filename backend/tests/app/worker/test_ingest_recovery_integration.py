import asyncio
import os
from contextlib import closing
from uuid import uuid4

import httpx
import pytest
import structlog
from fastapi import FastAPI
from pymilvus import MilvusClient
from redis.asyncio import Redis
from sqlalchemy import insert, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from structlog.testing import capture_logs

from ai_read_harness.rag.parsing.errors import RetryableParseError
from app.bootstrap import worker
from app.gateway.http import install_api
from app.infra.database.models import Base
from app.infra.queue.redis_stream import RedisStreamIngestQueue
from app.infra.storage.memory import InMemoryObjectStorage
from app.infra.vector.milvus import MilvusChunkIndex
from app.modules.books.models import Book, BookJob


async def test_worker_recovers_vector_write_and_ack_with_real_dependencies(monkeypatch):
    postgres = os.getenv("TEST_KEYWORD_POSTGRES_URL")
    redis_url = os.getenv("TEST_INGEST_REDIS_URL")
    if not postgres or not redis_url or os.getenv("RUN_MILVUS_INTEGRATION") != "1":
        pytest.skip("requires isolated PostgreSQL, Redis and Milvus integration endpoints")

    namespace = f"test_ingest_{uuid4().hex}"
    dimensions = 8
    config = worker.settings
    monkeypatch.setattr(config, "queue", config.queue.model_copy(update={
        "backend": "redis", "redis_url": redis_url, "stream": namespace, "group": namespace,
    }))
    monkeypatch.setattr(config, "storage", config.storage.model_copy(update={"backend": "s3"}))
    monkeypatch.setattr(config, "vector", config.vector.model_copy(update={
        "chunk_collection": namespace, "index_type": "FLAT",
    }))
    monkeypatch.setattr(config, "embedding", config.embedding.model_copy(update={
        "provider": "dashscope", "api_key": "local-test", "dimension": dimensions,
    }))
    monkeypatch.setattr(config, "worker", config.worker.model_copy(update={
        "block_ms": 10, "batch_size": 1, "max_attempts": 2, "claim_idle_ms": 20,
    }))
    root_engine = create_async_engine(postgres)
    engine = create_async_engine(postgres, connect_args={"server_settings": {"search_path": namespace}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    redis = Redis.from_url(redis_url)
    producer = RedisStreamIngestQueue(redis_url=redis_url, stream=namespace, redis_client=redis)
    storage = InMemoryObjectStorage()
    source = "天之道，利而不害。圣人之道，为而不争。".encode()
    await storage.put(key="recover", data=source, content_type="text/plain")
    read_source = storage.get
    write_vectors = MilvusChunkIndex.upsert
    writes = 0

    async def get_source(*, key):
        if key == "exhaust":
            raise RetryableParseError("simulated transient parsing failure")
        return await read_source(key=key)

    async def interrupt_after_upsert(index, book_id, orders, vectors):
        nonlocal writes
        await write_vectors(index, book_id, orders, vectors)
        writes += 1
        if writes == 1:
            raise OSError("simulated interruption after Milvus upsert")

    class EmbeddingStub:
        def __init__(self, *args):
            pass

        async def embed(self, texts):
            return [[1.0] + [0.0] * (dimensions - 1) for _ in texts]

    async def db_ready():
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    for key, value in {
        "engine": engine, "AsyncSessionFactory": sessions, "check_database": db_ready,
        "close_database": engine.dispose, "build_object_storage": lambda _: storage,
        "build_mineru_client": lambda _: None, "DashScopeEmbedder": EmbeddingStub,
    }.items():
        monkeypatch.setattr(worker, key, value)
    monkeypatch.setattr(storage, "get", get_source)
    monkeypatch.setattr(MilvusChunkIndex, "upsert", interrupt_after_upsert)

    app = FastAPI()
    install_api(app)

    @app.post("/ingest/{book_id}")
    async def enqueue(book_id: str):
        await producer.enqueue(job_id=book_id, book_id=book_id, job_type="ingest", mode="full")
        return {}

    async def job(book_id):
        async with sessions() as session:
            return (await session.execute(select(BookJob).where(BookJob.id == book_id))).scalar_one()

    async def exercise(loop):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            for book_id in ("recover", "exhaust"):
                response = await client.post(f"/ingest/{book_id}", headers={"X-Request-Id": f"req-{book_id}"})
                assert response.status_code == 200
                assert response.headers["X-Request-Id"] == f"req-{book_id}"
                assert await loop.run_once() == 0
                assert (await job(book_id)).finished_at is None
                await asyncio.sleep(0.05)
                if book_id == "recover":
                    assert await loop.run_once() == 1
                    completed = await job(book_id)
                    assert completed.finished_at and completed.progress == 100 and not completed.error
                    assert writes == 2

        ack = loop._consumer.ack

        async def fail_ack(message_id):
            assert (await job("exhaust")).error["code"] == "INGEST_RETRIES_EXHAUSTED"
            raise OSError("simulated Redis ACK failure")

        with monkeypatch.context() as fault:
            fault.setattr(loop._consumer, "ack", fail_ack)
            with pytest.raises(OSError, match="ACK failure"):
                await loop.run_once()
        finished = (await job("exhaust")).finished_at
        await asyncio.sleep(0.05)
        assert loop._consumer.ack == ack
        assert await loop.run_once() == 1
        assert (await job("exhaust")).finished_at == finished
        assert (await redis.xpending(namespace, namespace))["pending"] == 0

    monkeypatch.setattr(worker.WorkerLoop, "run_forever", exercise)
    try:
        async with root_engine.begin() as conn:
            await conn.execute(text(f"CREATE SCHEMA {namespace}"))
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(insert(Book), [
                dict(id=name, user_id="reader", status="uploaded", title=name, file_name="source.txt",
                     file_size=len(source), file_sha256="a" * 64, file_mime="text/plain", storage_path=name)
                for name in ("recover", "exhaust")
            ])
            await conn.execute(insert(BookJob), [
                dict(id=name, book_id=name, type="ingest", stage="parse") for name in ("recover", "exhaust")
            ])
        with capture_logs(processors=[structlog.contextvars.merge_contextvars]) as events:
            await worker.run_worker()
        for book_id in ("recover", "exhaust"):
            relevant = [event for event in events if event.get("job_id") == book_id and event.get("message_id")]
            assert {"ingest_job_enqueued", "worker_message_acked"} <= {event["event"] for event in relevant}
            assert {event["request_id"] for event in relevant} == {f"req-{book_id}"}
            assert len({event["trace_id"] for event in relevant}) == 1
    finally:
        try:
            vector = config.vector
            with closing(MilvusClient(uri=vector.uri, token=vector.token, db_name=vector.db_name, timeout=10)) as client:
                if client.has_collection(namespace):
                    client.drop_collection(namespace)
        finally:
            try:
                await redis.delete(namespace)
            finally:
                await redis.aclose()
                await engine.dispose()
                async with root_engine.begin() as conn:
                    await conn.execute(text(f"DROP SCHEMA IF EXISTS {namespace} CASCADE"))
                await root_engine.dispose()
