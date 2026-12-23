import asyncio
from contextlib import asynccontextmanager
from time import perf_counter
from uuid import uuid4

from structlog import contextvars, get_logger

from ai_read_harness.events.models import RunEvent
from ai_read_harness.events.progress import ProgressEvent
from ai_read_harness.exceptions import ExecutionTimeoutError
from ai_read_harness.run.context import RunContext
from ai_read_harness.run.exceptions import RunCancellationRequested, RunOwnershipLost

logger = get_logger(__name__)


def trace_id() -> str:
    return uuid4().hex


@asynccontextmanager
async def run_telemetry(context: RunContext):
    started = perf_counter()
    outcome = "completed"
    error_code = None
    with contextvars.bound_contextvars(run_id=context.run_id, attempt=context.attempt):
        try:
            yield
        except asyncio.CancelledError:
            outcome = "interrupted"
            raise
        except Exception as error:
            if isinstance(error, RunOwnershipLost):
                outcome = "ownership_lost"
            elif isinstance(error, RunCancellationRequested):
                outcome = "cancel_requested"
            elif isinstance(error, ExecutionTimeoutError):
                outcome = "timed_out"
            else:
                outcome = "failed"
            error_code = getattr(error, "code", "EXECUTION_FAILED")
            raise
        finally:
            try:
                event = RunEvent(
                    run_id=context.run_id,
                    attempt=context.attempt,
                    outcome=outcome,
                    elapsed_ms=round((perf_counter() - started) * 1000, 1),
                    error_code=error_code,
                )
                logger.info("run_attempt_observed", **event.model_dump())
            except Exception:
                # Telemetry failures must never replace the execution outcome.
                pass


class LoggingObserver:
    """Only the approved scalar fields, never the request or execution context."""

    def observe(self, event: ProgressEvent) -> None:
        logger.info("harness_event", **event.model_dump(mode="json", exclude_none=True))
