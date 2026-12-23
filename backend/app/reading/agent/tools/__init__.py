"""Read-only book tools bound by the host on every attempt."""

import asyncio
import json
from dataclasses import dataclass
from hashlib import sha256
from bisect import bisect_right
from ai_read_harness.agent.config import PolicyIdentity
from ai_read_harness.tools import ToolBinding, ToolEffect, ToolRegistry, RetryPolicy
from app.books.reading import chapters, search_passages, visible_version
from app.books.indexing import passage
from app.books.service import Library
from app.reading.models import InvalidReading


@dataclass(frozen=True)
class ReadingToolScope:
    user_id: str
    book_id: str
    version_id: str
    reading_scope: str
    readable_end: int


@dataclass(frozen=True)
class Access:
    library: Library
    scope: ReadingToolScope
    notes: object | None = None
    ids: tuple[str, ...] = ()
    preview: object | None = None
    identity = PolicyIdentity(name="reading.access", version="1", configuration={})

    async def check(self, context, request):
        if self.preview:
            self.preview.model()
        s = self.scope
        if self.ids:
            await self.notes.check(s.user_id, s.book_id, list(self.ids))
        length = await self.library.store.published_length(
            s.user_id, s.book_id, s.version_id
        )
        if not 0 <= s.readable_end <= length:
            raise InvalidReading()


def evidence(version, p):
    a = p.anchor
    marker = sha256(
        f"{a.book_id}/{a.version_id}/{a.start}/{a.end}".encode()
    ).hexdigest()[:24]
    return dict(
        citation_id="ref-" + marker,
        start=a.start,
        end=a.end,
        text=p.text,
        page_start=p.page,
        page_end=bisect_right(version.pages, a.end - 1) or None,
        heading_path=[h[:120] for h in p.headings[-4:] if h.strip()],
    )


def structure(version, body, bound, args):
    pos = args.get("position")
    if pos is not None and pos >= bound:
        return {"error": "outside_readable_range"}
    entries = chapters(version, bound)
    if "max_depth" in args:
        entries = [c for c in entries if c["level"] <= args["max_depth"]]
    offset = args.get("offset", 0)
    take = args.get("limit", 50)
    rows = []
    size = 0
    for item in entries[offset : offset + take]:
        size += len(item["title"]) + 60
        if size > 3200:
            break
        rows.append(item)
    nxt = offset + len(rows)
    out = dict(chapters=rows, next_offset=nxt if nxt < len(entries) else None)
    if pos is not None:
        out["path"] = [h[:120] for h in passage(version, body, pos, pos).headings[-4:]]
    return out


def read(version, body, bound, args):
    start = args["start"]
    if start >= bound:
        return {"error": "outside_readable_range"}
    end = min(bound, start + args.get("length", 2000))
    return dict(
        **evidence(version, passage(version, body, start, end)),
        has_previous=start > 0,
        has_next=end < bound,
        next_start=end if end < bound else None,
    )


# Leave room for instructions, schemas and three parallel tool messages.
SEARCH_BYTES = 3400


def replay_bytes(output):
    # Tool content is itself a JSON string inside the model request.
    content = json.dumps({"output": output}, ensure_ascii=False, separators=(",", ":"))
    return len(json.dumps(content, ensure_ascii=False).encode("utf-8"))


def search(version, body, bound, args, ranked=None):
    start = args.get("start", 0)
    end = min(bound, args.get("end", bound))
    if not args["query"].strip() or start >= end:
        return {"error": "invalid_search_range_or_query"}
    mode = args.get("mode", "hybrid")
    hits = []
    output = dict(mode=mode, hits=hits, truncated=False)
    results = (
        ((hit, None) for hit in ranked)
        if ranked is not None
        else search_passages(
            version, body, start, end, args["query"], args.get("limit", 5), mode
        )
    )
    for p, match in results:
        row = evidence(version, p)
        if match:
            row.update(match_start=match[0], match_end=match[1])
        hits.append(row)
        if replay_bytes(output) > SEARCH_BYTES:
            if len(hits) == 1:
                # Preserve the first match even for unusually long chapter paths.
                row["heading_path"] = []
                if replay_bytes(output) > SEARCH_BYTES:
                    # Escapes or four-byte characters can overflow even one chunk.
                    # Rebuild the anchor and citation ID around the literal match.
                    left, right = p.anchor.start, p.anchor.end
                    at = body.find(args["query"], left, right)
                    if at < 0:
                        at = left
                    lo = max(left, at - 64)
                    hi = min(right, at + len(args["query"]) + 64)
                    short = evidence(version, passage(version, body, lo, hi))
                    row.update(short, heading_path=[])
                    output["truncated"] = True
                    break
                continue
            hits.pop()
            output["truncated"] = True
            break
    return output


def integer(low=0, high=None):
    return {"type": "integer", "minimum": low, **({"maximum": high} if high else {})}


TOOLS = {
    "structure": (
        structure,
        "分页列出可读目录，position 可查路径，offset 从 0 开始。",
        [],
        dict(
            position=integer(),
            max_depth=integer(1),
            offset=integer(),
            limit=integer(1, 50),
        ),
    ),
    "read": (
        read,
        "从 start 连续读取原文，length 默认 2000，按 next_start 继续。",
        ["start"],
        dict(start=integer(), length=integer(1, 8192)),
    ),
    "search": (
        search,
        "在 [start,end) 内混合检索，或用 exact 按顺序查找完全匹配的字符串。优先选一种，证据不足再补查。truncated 表示仅返回部分命中，可按坐标读取原文。",
        ["query"],
        dict(
            query={"type": "string", "minLength": 1, "maxLength": 256},
            mode={"type": "string", "enum": ["hybrid", "exact"]},
            start=integer(),
            end=integer(),
            limit=integer(1, 10),
        ),
    ),
}


def registry(access):
    result = ToolRegistry()
    s = access.scope

    def bind(fn, name):
        async def handle(call, context):
            # JSON Schema considers integral floats integers. Normalize them for slicing.
            args = {
                k: int(v) if isinstance(v, float) else v
                for k, v in call.arguments.items()
            }
            version, body, _ = await access.library.store.document(
                s.user_id, s.book_id, s.version_id
            )
            if s.readable_end > len(body):
                raise InvalidReading()
            if access.preview:
                access.preview.tool(name)
            visible = visible_version(version, body, s.readable_end)
            if (
                name == "search"
                and access.library.cloud
                and s.readable_end == len(body)
                and s.reading_scope == "FULL_BOOK"
                and args.get("mode", "hybrid") == "hybrid"
                and args.get("start", 0) == 0
                and args.get("end", len(body)) == len(body)
                and args["query"].strip()
            ):
                from app.books.models import NotReady

                try:
                    ranked = await access.library.search(
                        s.user_id,
                        s.book_id,
                        args["query"],
                        args.get("limit", 5),
                        s.version_id,
                    )
                except NotReady:
                    pass
                else:
                    return search(visible, body, len(body), args, ranked)
            return await asyncio.to_thread(
                fn, visible, body[: s.readable_end], s.readable_end, args
            )

        return handle

    for name, (fn, description, required, props) in TOOLS.items():
        result.register(
            ToolBinding(
                source="book",
                name=name,
                description=description,
                input_schema=dict(
                    type="object",
                    properties=props,
                    required=required,
                    additionalProperties=False,
                ),
                output_schema={"type": "object"},
                handler=bind(fn, name),
                effect=ToolEffect.READ_ONLY,
                retry_policy=RetryPolicy.SAFE,
            )
        )
    return result
