"""One user-approved query per attempt. Model arguments cannot change it."""

import asyncio

from ai_read_harness.tools import RetryPolicy, ToolBinding, ToolEffect
from . import replay_bytes


def bind_search(registry, provider, query, preview, frozen=None):
    lock = asyncio.Lock()
    cached = None

    async def search(call, context):
        nonlocal cached
        async with lock:
            if cached is not None:
                return cached
            preview.tool("web__search")
            rows = (
                [item.model_dump() for item in frozen]
                if frozen is not None
                else await provider(query)
            )
            if rows is None:
                cached = {"web_results": None, "error": "search_failed"}
                return cached
            pages = []
            cached = {"web_results": pages}
            for number, row in enumerate(rows[:5], 1):
                pages.append(
                    dict(
                        number=number,
                        title=row["title"],
                        url=row["url"],
                        snippet=row["snippet"],
                    )
                )
                if replay_bytes(cached) > 7200:
                    pages.pop()
                    break
            return cached

    registry.register(
        ToolBinding(
            source="web",
            name="search",
            description="使用本轮用户确认的关键词搜索互联网，返回带编号的网页摘要。无需参数。",
            input_schema={
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            },
            output_schema={"type": "object"},
            handler=search,
            effect=ToolEffect.READ_ONLY,
            retry_policy=RetryPolicy.NEVER,
        )
    )
