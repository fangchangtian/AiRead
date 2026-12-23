"""Agent-driven public search. Queries come from the model, profiles stay bounded."""

import asyncio

from ai_read_harness.tools import RetryPolicy, ToolBinding, ToolEffect
from . import replay_bytes

MAX_QUERIES = 4
MAX_RESULTS = 5
MAX_BYTES = 7200


def bind_search(registry, provider, preview):
    lock = asyncio.Lock()
    cache: dict[str, dict] = {}
    used: set[str] = set()

    def normalize(value):
        if not isinstance(value, str) or "\0" in value:
            return ""
        query = " ".join(value.split())
        return query if query and len(query) <= 256 else ""

    async def search(call, context):
        query = normalize(call.arguments.get("query"))
        if not query:
            return {"error": "invalid_query"}
        async with lock:
            if query in cache:
                return cache[query]
            if len(used) >= MAX_QUERIES:
                return {"error": "search_limit_exceeded"}
            used.add(query)
            preview.tool("web__search")
            rows = await provider(query)
            if rows is None:
                cache[query] = {
                    "query": query,
                    "web_results": None,
                    "error": "search_failed",
                }
                return cache[query]
            pages = []
            cache[query] = {"query": query, "web_results": pages}
            for number, row in enumerate(rows[:MAX_RESULTS], 1):
                pages.append(
                    dict(
                        number=number,
                        title=row["title"],
                        url=row["url"],
                        snippet=row["snippet"],
                    )
                )
                if replay_bytes(cache[query]) > MAX_BYTES:
                    pages.pop()
                    break
            return cache[query]

    registry.register(
        ToolBinding(
            source="web",
            name="search",
            description=(
                "分析任务后生成简洁、公开的查询词搜索互联网，返回带编号的网页摘要。"
                "查询词不得包含隐私信息、个人笔记、历史对话或未公开的书籍原文。"
                "重复同一查询返回同一结果，最多进行数次不同查询。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "minLength": 1, "maxLength": 256}
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            output_schema={"type": "object"},
            handler=search,
            effect=ToolEffect.READ_ONLY,
            retry_policy=RetryPolicy.NEVER,
        )
    )
