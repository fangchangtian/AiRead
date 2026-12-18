import hashlib
import json

from ai_read_harness.exceptions import ConfigurationError
from ai_read_harness.middleware import RunMiddleware
from ai_read_harness.runtime.runner import RunRunner

from app.core.settings import Settings
from app.infra.observability import run_telemetry
from app.modules.reading.context.strategy import READING_SELECTION_VERSION

MIDDLEWARE = {"telemetry": run_telemetry}


def build_reading_runner(config: Settings, *, tracing: RunMiddleware | None = None) -> tuple[RunRunner, str]:
    try:
        middleware = tuple(MIDDLEWARE[name] for name in config.runtime.middleware)
    except KeyError as error:
        raise ConfigurationError("runtime.middleware contains an unregistered name") from error
    if tracing is not None:
        middleware = (*middleware, tracing)
    snapshot = {
        "runtime": config.runtime.model_dump(mode="json"),
        "retrieval": config.retrieval.model_dump(mode="json"),
        "chat_model": config.llm.chat_model,
        "reading_selection_version": READING_SELECTION_VERSION,
        "reading_context_window_tokens": config.llm.reading_context_window_tokens,
        "reading_context_shares": config.llm.reading_context_shares,
        "embedding_model": config.embedding.model,
        "rerank_model": config.rerank.model,
        "rerank_provider": config.rerank.provider,
    }
    if not config.llm.reading_context_token_selection_enabled:
        snapshot["reading_context_token_selection_enabled"] = False
    if config.llm.reading_agent_enabled:
        snapshot["reading_agent_enabled"] = True
        if config.llm.reading_agent_backend == "langgraph":
            snapshot["reading_agent_backend"] = "langgraph"
        if config.web_search.enabled:
            snapshot["reading_web_search"] = config.web_search.model_dump(mode="json", exclude={"api_key"})
    if config.llm.reading_memory_enabled:
        snapshot["reading_memory"] = "post_commit_v1"
    if config.llm.reading_turn_max_tokens is not None:
        snapshot["reading_turn_max_tokens"] = config.llm.reading_turn_max_tokens
    version = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
    return RunRunner(middleware), version
