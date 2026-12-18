from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager
from contextvars import ContextVar
from functools import partial
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from ai_read_harness.exceptions import HarnessError
from ai_read_harness.models.exceptions import LLMTimeoutError
from ai_read_harness.middleware import RunMiddleware
from ai_read_harness.run.context import RunContext
from ai_read_harness.run.exceptions import RunCancellationRequested, RunLeaseLost

from app.core.exceptions import ApplicationError
from app.core.logging import get_logger

if TYPE_CHECKING:
    from langfuse import Langfuse

    from app.core.settings import LangfuseSettings

logger = get_logger(__name__)
_active_client: ContextVar[Langfuse | None] = ContextVar("reading_langfuse", default=None)
T = TypeVar("T")


@contextmanager
def _sdk_context(factory: Callable[[], AbstractContextManager[T]]) -> Iterator[T | None]:
    try:
        manager = factory()
        value = manager.__enter__()
    except Exception:
        logger.warning("reading_trace_context_failed", action="enter")
        yield None
        return
    try:
        yield value
    finally:
        try:
            # Use an explicit error code. The SDK must not record the original exception or traceback.
            manager.__exit__(None, None, None)
        except Exception:
            logger.warning("reading_trace_context_failed", action="exit")


def update_observation(observation: Any, **attributes: Any) -> None:
    if observation is not None:
        try:
            observation.update(**attributes)
        except Exception:
            logger.warning("reading_trace_update_failed")


def _record_failure(observation: Any, error: BaseException, *, deadline: float | None = None) -> None:
    cause = error.__cause__
    code = next((type(exc).code for exc in (cause, error) if isinstance(exc, (HarnessError, ApplicationError))), None)
    if isinstance(error, (TimeoutError, LLMTimeoutError)) or isinstance(cause, LLMTimeoutError) or code == "READING_TURN_TIMEOUT":
        outcome, code = "timeout", code or "EXECUTION_TIMEOUT"
    elif isinstance(error, (asyncio.CancelledError, RunCancellationRequested)):
        expired = deadline is not None and asyncio.get_running_loop().time() >= deadline
        outcome, code = ("timeout", "EXECUTION_TIMEOUT") if expired else ("cancelled", "RUN_CANCELLED")
    elif isinstance(error, RunLeaseLost):
        outcome, code = "lease_lost", "RUN_LEASE_LOST"
    else:
        outcome, code = "failed", code or "EXECUTION_FAILED"
    update_observation(observation, level="WARNING" if outcome == "cancelled" else "ERROR", status_message=code,
                       metadata={"outcome": outcome, "error_code": code})


@contextmanager
def reading_observation(
    name: str, *, as_type: Literal["span", "generation", "retriever"] = "span", model: str | None = None,
    metadata: dict | None = None,
) -> Iterator[Any]:
    client = _active_client.get()
    if client is None:
        yield None
        return
    with _sdk_context(lambda: client.start_as_current_observation(
        name=name, as_type=as_type, model=model, metadata=metadata,
    )) as observation:
        try:
            yield observation
        except (Exception, asyncio.CancelledError) as error:
            if as_type != "generation":
                _record_failure(observation, error)
            raise


@asynccontextmanager
async def _trace_run(client: Langfuse, context: RunContext) -> AsyncIterator[None]:
    from langfuse import propagate_attributes

    metadata: dict[str, str | int] = {"run_id": context.run_id, "config_version": context.config_version}
    if context.attempt is not None:
        metadata["attempt"] = context.attempt
    with _sdk_context(lambda: client.start_as_current_observation(
        name="reading.run", metadata=metadata,
    )) as root:
        if root is None:
            yield
            return
        with _sdk_context(lambda: propagate_attributes(session_id=context.thread_id)):
            token = _active_client.set(client)
            try:
                yield
            except (Exception, asyncio.CancelledError) as error:
                _record_failure(root, error, deadline=context.deadline)
                raise
            else:
                update_observation(root, metadata={"outcome": "completed"})
            finally:
                _active_client.reset(token)


@asynccontextmanager
async def open_reading_tracing(config: LangfuseSettings) -> AsyncIterator[RunMiddleware | None]:
    client = None
    if config.enabled:
        public_key = config.public_key.strip()
        secret_key = config.secret_key.get_secret_value().strip()
        if public_key and secret_key:
            try:
                from langfuse import Langfuse
                from opentelemetry.sdk.trace import TracerProvider

                # A private provider keeps instrumentation from other libraries out of these exports.
                client = Langfuse(public_key=public_key, secret_key=secret_key, base_url=config.base_url.strip(),
                                  environment=config.environment, tracing_enabled=True, timeout=3,
                                  tracer_provider=TracerProvider())
            except Exception:
                logger.warning("reading_trace_initialization_failed")
        else:
            logger.warning("reading_trace_credentials_missing")
    try:
        yield partial(_trace_run, client) if client is not None else None
    finally:
        if client is not None:
            try:
                await asyncio.to_thread(client.shutdown)
            except Exception:
                logger.warning("reading_trace_shutdown_failed")
