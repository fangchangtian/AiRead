import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel

from ai_read_harness.checkpoints.state import ToolCall, ToolResult
from ai_read_harness.run.context import RunContext
from ai_read_harness.tools import ToolBinding
from app.core.logging import get_logger
from app.infra.retrieval.keyword import normalize_query
from app.modules.books.exceptions import BookNotReady
from app.modules.reading.citations import Citation, EvidenceTable
from app.modules.reading.context.providers import ReadingScope
from app.modules.reading.contracts import EvidenceSeed
from app.modules.reading.retrieval import HybridSearchResult, HybridSearchUnavailable

SEARCH_BOOK = "reading__search_book"
MAX_SEARCHES = 2
MAX_NEW_PASSAGES = 3
logger = get_logger(__name__)


class SearchOutput(BaseModel):
    status: Literal["searched", "already_searched", "unavailable", "invalid_query", "limit", "index_changed"]
    evidence: tuple[Citation, ...] = ()


@dataclass(frozen=True, slots=True)
class BookSearch:
    scope: ReadingScope
    seed: EvidenceSeed
    retrieve: Callable[[str], Awaitable[HybridSearchResult]]
    tool_results: Callable[[], tuple[ToolResult, ...]]

    def binding(self) -> ToolBinding:
        return ToolBinding(
            source="reading", name="search_book",
            description="用新查询补查当前书籍。只返回尚未提供的原文片段。",
            input_schema={
                "type": "object", "properties": {"query": {"type": "string", "minLength": 1, "maxLength": 256}},
                "required": ["query"], "additionalProperties": False,
            },
            handler=self.search, retry_safe=True,
        )

    def previous(self) -> tuple[tuple[ToolCall, SearchOutput], ...]:
        return tuple(
            (result.call, SearchOutput.model_validate(result.output))
            for result in self.tool_results()
            if result.call.name == SEARCH_BOOK and result.error_code is None
        )

    def usable_evidence(self) -> tuple[Citation, ...]:
        outputs = tuple(output for _, output in self.previous())
        if any(output.status == "index_changed" for output in outputs):
            raise BookNotReady("书籍索引已变更，请重新检索")
        return tuple(entry for output in outputs for entry in output.evidence)

    def unavailable(self) -> bool:
        return any(output.status == "unavailable" for _, output in self.previous())

    async def search(self, call: ToolCall, _: RunContext) -> dict:
        try:
            query = normalize_query(call.arguments["query"])
        except ValueError:
            return SearchOutput(status="invalid_query").model_dump(mode="json")

        previous = self.previous()
        if any(output.status == "index_changed" for _, output in previous):
            return SearchOutput(status="index_changed").model_dump(mode="json")
        if query == self.seed.query or any(
            output.status == "searched" and normalize_query(prior.arguments["query"]) == query
            for prior, output in previous
        ):
            return SearchOutput(status="already_searched").model_dump(mode="json")
        if sum(output.status in {"searched", "unavailable"} for _, output in previous) >= MAX_SEARCHES:
            return SearchOutput(status="limit").model_dump(mode="json")

        try:
            async with asyncio.timeout(6):
                logger.info("reading_agent_search", run_id=self.scope.run_id)
                result = await self.retrieve(query)
        except (HybridSearchUnavailable, TimeoutError):
            return SearchOutput(status="unavailable").model_dump(mode="json")
        except BookNotReady:
            return SearchOutput(status="index_changed").model_dump(mode="json")
        if result.book_id != self.scope.book_id or result.index_version != self.scope.index_version:
            return SearchOutput(status="index_changed").model_dump(mode="json")

        known = {entry.ord for entry in self.seed.evidence.entries}
        known.update(entry.ord for _, output in previous for entry in output.evidence)
        found = EvidenceTable.from_result(result, self.scope.book_id)
        new = [entry for entry in found.entries if entry.ord not in known][:MAX_NEW_PASSAGES]
        return SearchOutput(status="searched", evidence=tuple(
            entry.model_copy(update={"citation_id": f"C{index}"})
            for index, entry in enumerate(new, start=len(known) + 1)
        )).model_dump(mode="json")
