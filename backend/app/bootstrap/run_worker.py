import asyncio
import signal
import sys
from datetime import timedelta
from functools import partial
from uuid import UUID

from app.bootstrap.reading import ReadingRuntime, bind_reading_callbacks, open_reading_runtime
from app.bootstrap.run_dispatch import serve_redis_dispatch
from app.core.settings import settings
from app.core.logging import configure_logging, get_logger
from app.gateway.schemas.reading import TurnResponse
from app.infra.checkpointer.run_saver import RunGraphSaver
from app.modules.reading.context.budget import ReadingModelBudget
from app.modules.reading.position import ReadingAnchor
from app.modules.reading.workflows.agent_qa import supplement_reading_evidence
from app.modules.reading.workflows.web_fallback import WebFallback
from app.modules.runs.execution import RunExecution
from app.modules.runs.repository import AgentRun
from app.modules.runs.worker import RunWorker, stop_run_worker

logger = get_logger(__name__)


def build_reading_worker(runtime: ReadingRuntime) -> RunWorker:
    chat = runtime.chat
    if chat is None:
        raise ValueError("Run Worker 需要 RETRIEVAL_QA_ENABLED=true")
    agent_model = getattr(runtime, "agent_model", None)
    agent_graph_pool = getattr(runtime, "agent_graph_pool", None)
    search_web = getattr(runtime, "search_web", None)

    async def execute_reading(run: AgentRun, execution: RunExecution):
        logger.info(
            "reading_run_mode", run_id=str(run.id), agent_enabled=agent_model is not None,
            memory_enabled=settings.llm.reading_memory_enabled, model=settings.llm.chat_model.strip(),
            agent_backend=settings.llm.reading_agent_backend if agent_model is not None else None,
        )
        session_id = UUID(run.input["session_id"])
        rewrite, generate = bind_reading_callbacks(chat, runtime.reading, run.user_id, session_id)
        supplement = None
        graph_saver = None
        finalize = None
        if agent_model is not None:
            graph_saver = RunGraphSaver(agent_graph_pool, run.id, run.attempt) if agent_graph_pool is not None else None
            supplement = partial(
                supplement_reading_evidence, execution=execution, model=agent_model,
                model_name=settings.llm.chat_model.strip(), max_total_tokens=settings.llm.reading_turn_max_tokens,
                retrieve=runtime.reading.retrieve_for_turn,
            )
            if search_web is not None:
                finalize = WebFallback(
                    execution, search_web, runtime.reading.ensure_current_turn_book,
                    ReadingModelBudget(chat, settings.llm.reading_turn_max_tokens, settings.llm.reading_context_shares),
                    settings.web_search.timeout_seconds,
                )
        elif execution.state.step == "start":
            await execution.checkpoint("reading_turn")
        anchor = run.input.get("reading_anchor")
        turn = await runtime.reading.run_turn(
            run.user_id, session_id, UUID(run.input["turn_id"]), run.input["question"],
            generate=generate, rewrite=rewrite, managed_run=True, run_context=execution.context,
            ensure_active=execution.ensure_active,
            reading_anchor=ReadingAnchor.model_validate(anchor) if anchor is not None else None,
            supplement=supplement, graph_saver=graph_saver, finalize=finalize,
        )
        return TurnResponse.from_turn(turn).model_dump(mode="json")

    dispatch = settings.run_dispatch
    external = dispatch.worker_mode == "external"
    return RunWorker(
        runtime.runs, runtime.runner, execute_reading, workflow="reading", config_version=runtime.config_version,
        timeout_seconds=settings.runtime.turn_timeout_seconds,
        lease=timedelta(seconds=dispatch.lease_seconds) if external else None,
        heartbeat_seconds=dispatch.heartbeat_seconds if external else None,
    )


async def run_worker(stop: asyncio.Event) -> None:
    if settings.run_dispatch.worker_mode != "external":
        raise ValueError("独立 Run Worker 需要 RUN_WORKER_MODE=external")
    if not settings.retrieval.qa_enabled:
        raise ValueError("独立 Run Worker 需要 RETRIEVAL_QA_ENABLED=true")

    async with open_reading_runtime() as runtime:
        worker = build_reading_worker(runtime)
        queue_backend = settings.run_dispatch.queue_backend
        serve = serve_redis_dispatch(runtime.runs, worker, stop) if queue_backend == "redis" else worker.serve(stop)
        task = asyncio.create_task(serve, name="reading-run-worker")
        try:
            logger.info("reading_run_worker_started", config_version=runtime.config_version, queue_backend=queue_backend)
            async with asyncio.TaskGroup() as tasks:
                shutdown = tasks.create_task(stop.wait())
                await asyncio.wait((task, shutdown), return_when=asyncio.FIRST_COMPLETED)
                shutdown.cancel()
        finally:
            stop.set()
            await stop_run_worker(task, grace_seconds=settings.run_dispatch.shutdown_grace_seconds)
        logger.info("reading_run_worker_stopped")


async def _run_until_signal() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    def request_stop(signum, frame):
        loop.call_soon_threadsafe(stop.set)

    previous = {sig: signal.signal(sig, request_stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        await run_worker(stop)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def main() -> None:
    configure_logging(
        settings.logging.level, settings.logging.format, service_role="run_worker", sql_echo=settings.db.echo
    )
    if sys.platform == "win32":
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            runner.run(_run_until_signal())
    else:
        asyncio.run(_run_until_signal())


if __name__ == "__main__":
    main()
