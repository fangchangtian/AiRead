import asyncio
from contextlib import AsyncExitStack, suppress
from datetime import timedelta
from uuid import UUID

from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from app.core.settings import settings
from app.core.logging import get_logger
from app.infra.database.session import AsyncSessionFactory
from app.infra.queue.run_stream import RunStreamPublisher
from app.infra.queue.stream_consumer import RedisStreamConsumer, StreamMessage
from app.modules.runs.outbox import RunOutboxDispatcher
from app.modules.runs.repository import RunRepository
from app.modules.runs.worker import RunWorker

logger = get_logger(__name__)


async def _pause(stop: asyncio.Event, seconds: float) -> None:
    with suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)


async def consume_dispatch(consumer: RedisStreamConsumer, worker: RunWorker, message: StreamMessage) -> None:
    try:
        dispatch_id = UUID(message.fields["dispatch_id"])
        run_id = UUID(message.fields["run_id"])
    except (KeyError, ValueError):
        logger.warning("run_dispatch_invalid_message", message_id=message.id)
    else:
        claimed = await worker.run_dispatched(dispatch_id, run_id)
        if not claimed:
            logger.info("run_dispatch_not_claimed", run_id=str(run_id), dispatch_id=str(dispatch_id), message_id=message.id)
    # After a successful claim PostgreSQL owns its recovery. An exception leaves the message pending.
    await consumer.ack(message.id)


async def _serve_consumer(consumer: RedisStreamConsumer, worker: RunWorker, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await consumer.start()
            while not stop.is_set():
                messages = await consumer.claim_idle(count=1, idle_ms=30_000)
                if not messages:
                    messages = await consumer.read_new(count=1, block_ms=500)
                for message in messages:
                    if stop.is_set():
                        return
                    await consume_dispatch(consumer, worker, message)
        except (RedisError, SQLAlchemyError, TimeoutError) as error:
            logger.warning("run_dispatch_consumer_unavailable", error_type=type(error).__name__)
            await _pause(stop, 1)


async def _serve_dispatcher(dispatcher: RunOutboxDispatcher, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            if await dispatcher.dispatch_one():
                continue
        except SQLAlchemyError as error:
            logger.warning("run_dispatch_store_unavailable", error_type=type(error).__name__)
        await _pause(stop, 0.5)


async def _serve_sweeper(runs: RunRepository, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            scheduled = await runs.schedule_dispatches("reading", repair_after=timedelta(seconds=30))
            if scheduled:
                logger.info("run_dispatches_repaired", count=scheduled)
        except SQLAlchemyError as error:
            logger.warning("run_dispatch_sweep_unavailable", error_type=type(error).__name__)
        await _pause(stop, 1)


async def serve_redis_dispatch(runs: RunRepository, worker: RunWorker, stop: asyncio.Event) -> None:
    config = settings.run_dispatch
    redis_url = config.redis_url or settings.queue.redis_url
    async with AsyncExitStack() as resources:
        publisher = RunStreamPublisher(redis_url, config.stream)
        resources.push_async_callback(publisher.aclose)
        consumer = RedisStreamConsumer(redis_url=redis_url, stream=config.stream, group=config.group,
                                       consumer_name=settings.worker.consumer_name)
        resources.push_async_callback(consumer.aclose)
        dispatcher = RunOutboxDispatcher(AsyncSessionFactory, publisher.publish)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(_serve_dispatcher(dispatcher, stop))
            tasks.create_task(_serve_sweeper(runs, stop))
            tasks.create_task(_serve_consumer(consumer, worker, stop))
