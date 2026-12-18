import asyncio
from time import perf_counter

from ai_read_harness.checkpoints.state import ToolCall
from ai_read_harness.run.context import RunContext
from ai_read_harness.tools import ToolBinding
from app.core.logging import get_logger
from app.infra.observability.langfuse import reading_observation, update_observation
from app.infra.web_search.tavily import SearchWeb, WebSearchResult

SEARCH_WEB = "reading__search_web"
MAX_QUERY_LENGTH = 80
logger = get_logger(__name__)


def web_search_binding(search: SearchWeb, timeout: float) -> ToolBinding:
    async def handler(call: ToolCall, context: RunContext) -> dict:
        started = perf_counter()
        with reading_observation("reading.web_search", as_type="retriever") as observation:
            try:
                async with asyncio.timeout(timeout):
                    result = await search(str(call.arguments["query"]))
            except TimeoutError:
                result = WebSearchResult(status="timeout")
            metadata = {"outcome": result.status, "result_count": len(result.hits),
                        "elapsed_ms": round((perf_counter() - started) * 1000)}
            update_observation(observation, metadata=metadata)
            logger.info("reading_web_search", run_id=context.run_id, **metadata)
            return result.model_dump(mode="json")

    return ToolBinding(
        source="reading", name="search_web", description="按公开主题搜索网页资料。",
        input_schema={"type": "object", "required": ["query"], "additionalProperties": False,
                      "properties": {"query": {"type": "string", "minLength": 2, "maxLength": MAX_QUERY_LENGTH}}},
        handler=handler, timeout_seconds=timeout + 1,
    )
