import asyncio
import json
from types import SimpleNamespace
from datetime import datetime, timezone
import pytest
from pydantic import ValidationError
from ai_read_harness.models import (
    ModelBehavior,
    ModelCapabilities,
    ModelMessage,
    ModelResponse,
    ModelToolCall,
    ModelUsage,
    FinishReason,
    InputTokenCount,
)
from ai_read_harness.agent import AgentRunner
from ai_read_harness.agent.strategies.react import REACT
from ai_read_harness.agent.checkpoint import AgentCheckpointer
from ai_read_harness.runtime.execution import AgentExecutionFactory
from ai_read_harness.assembly import memory_runtime
from ai_read_harness.run.service import RunService
from ai_read_harness.run.models import RunOptions
from ai_read_harness.run.result import RunCompleted
from ai_read_harness.context.contracts import ContextCandidate
from ai_read_harness.context.budget import ContextBudget
from app.books.models import BookVersion, ReadingAnchor
from app.books.service import Library
from app.books.reading import visible_version
from ai_read_harness.agent.result import AgentStopped
from ai_read_harness.agent.stopping import AgentStopReason
from ai_read_harness.run.result import RunFailed
from app.reading.agent.input import build_input, dialogue
from app.reading.agent.context import ReadingSelector, ReadingRanker
from app.reading.agent.tools import structure, read, search
from app.reading.models import ReadingInput, Question, ReadingTurn
from app.reading.service import ReadingService
from app.reading.workflow import ReadingWorkflow

BODY = "可读原文可读秘密"
VERSION = BookVersion(
    book_id="b",
    version_id="v",
    length=len(BODY),
    pages=[0, 4, 6],
    chapters=[
        dict(level=1, title="第一章", start=0),
        dict(level=2, title="第二节", start=4),
        dict(level=1, title="秘密", start=6),
    ],
)


def anchor(a, b):
    return ReadingAnchor(book_id="b", version_id="v", start=a, end=b)


def question(**kw):
    return Question.model_validate(
        dict(
            session_id="s",
            version_id="v",
            question="解释",
            position=anchor(6, 6),
            reading_scope="UP_TO_POSITION",
        )
        | kw
    )


def snapshot(q):
    return ReadingInput(user_id="u", book_id="b", request=q, history=[])


def test_partial_page_titles():
    visible = visible_version(VERSION, BODY, 5)
    assert [c.title for c in visible.chapters] == ["第一章"]
    assert visible.length == 5
    md = VERSION.model_copy(
        update={
            "pages": [],
            "chapters": [VERSION.chapters[0].model_copy(update={"title": "可读原文"})],
        }
    )
    assert not visible_version(md, BODY, 3).chapters
    assert visible_version(md, BODY, 4).chapters


def test_bounds():
    for kw in [
        dict(position=None),
        dict(selection=anchor(4, 7)),
        dict(reading_scope="bad"),
    ]:
        with pytest.raises(ValidationError):
            question(**kw)
    assert question(position=anchor(0, 0)).readable_end == 0
    assert not structure(VERSION, BODY, 0, {})["chapters"]
    assert read(VERSION, BODY, 6, dict(start=6))["error"]
    row = read(VERSION, BODY, 6, dict(start=3))
    assert row["end"] == 6 and row["page_end"] == 2 and not row["has_next"]
    outline = structure(VERSION, BODY, 6, dict(position=5))
    assert [c["end"] for c in outline["chapters"]] == [6, 6]
    assert outline["path"] == ["第一章", "第二节"]
    for mode in ("hybrid", "exact"):
        assert not search(VERSION, BODY, 6, dict(query="秘密", mode=mode))["hits"]
        hits = search(
            VERSION, BODY, 6, dict(query="可读", start=2, end=200, mode=mode)
        )["hits"]
        assert hits and all(
            h["start"] >= 2 and h["end"] <= 6 and "秘密" not in str(h) for h in hits
        )
    hits = search(VERSION, BODY, 6, dict(query="可读", mode="exact"))["hits"]
    assert [h["match_start"] for h in hits] == [0, 4]


def test_initial_samples_and_history():
    text = "a" * 2000 + "x" * 800 + "b" * 2000
    q = question(position=anchor(4800, 4800), selection=anchor(0, 4800))
    refs = build_input(
        snapshot(q), "title", VERSION.model_copy(update={"length": 4800}), text, 4800
    ).context.references
    assert [
        (r.citation_metadata.char_start, r.citation_metadata.char_end) for r in refs[:2]
    ] == [(0, 2000), (2800, 4800)]
    assert refs[0].text == "a" * 2000 and refs[1].text == "b" * 2000
    turns = [
        ReadingTurn(
            **item.model_dump(),
            answer=str(i),
            task_id=str(i),
            turn_id=str(i),
            delivered_at=datetime.now(timezone.utc),
        )
        for i, item in enumerate(
            [
                question(),
                question(reading_scope="FULL_BOOK"),
                question(version_id="other"),
                q,
            ]
        )
    ]
    assert [m.content for m in dialogue(question(), turns)] == ["解释", "0"]
    assert len(dialogue(question(reading_scope="FULL_BOOK"), turns * 4)) == 16


def test_atomic_selection():
    items = tuple(ContextCandidate(str(i), "history", str(i), i, i) for i in range(6))

    def count(items):
        return InputTokenCount(tokens=1 + len(items), precision="exact")

    result = ReadingSelector().select(
        items,
        {str(i): None for i in range(6)},
        ReadingRanker(),
        ContextBudget(5, 1, None),
        count,
    )
    assert result.selected == items[-2:]


class Model:
    behavior = ModelBehavior(
        provider="offline", behavior_version="1", counting_version="1", generation={}
    )

    def __init__(self):
        self.requests = []

    def capabilities(self, model):
        return ModelCapabilities(context_window=32000, supports_tools=True)

    def count_input_tokens(self, request):
        return InputTokenCount(
            tokens=len(request.model_dump_json()), precision="estimated"
        )

    async def invoke(self, request, *, timeout_seconds, on_text=None):
        self.requests.append(request)
        usage = ModelUsage(total_tokens=500)
        if request.messages[-1].role == "user":
            task = json.loads(request.messages[-1].content)["task"]
            if task in ("clarify", "budget"):
                return ModelResponse(
                    finish_reason=FinishReason.STOP,
                    usage=ModelUsage(total_tokens=100001 if task == "budget" else 100),
                    message=ModelMessage(role="assistant", content="请指出段落。"),
                )
            calls = tuple(
                ModelToolCall(
                    provider_call_id=str(i), name="book__" + name, arguments=args
                )
                for i, (name, args) in enumerate(
                    [
                        ("structure", {}),
                        ("read", {"start": 0}),
                        ("search", {"query": "原", "mode": "exact"}),
                    ]
                )
            )
            return ModelResponse(
                finish_reason=FinishReason.TOOL_CALLS,
                usage=usage,
                message=ModelMessage(role="assistant", tool_calls=calls),
            )
        return ModelResponse(
            finish_reason=FinishReason.STOP,
            usage=usage,
            message=ModelMessage(role="assistant", content="已读"),
        )


class Store:
    async def get(self, user, key):
        return SimpleNamespace(book_id="b", title="title")

    async def published_length(self, *args):
        return len(BODY)

    async def document(self, *args):
        return VERSION, BODY, None


def test_oversized_search_reanchors_excerpt():
    from app.reading.agent.tools import SEARCH_BYTES, replay_bytes

    body = "🌊" * 840 + "孤舟" + "🌊" * 58
    version = VERSION.model_copy(update={"length": len(body), "chapters": []})
    # Exercise the byte limit independently of the indexer's paragraph windows.
    from app.books.indexing import passage

    out = search(
        version,
        body,
        len(body),
        dict(query="孤舟"),
        ranked=[passage(version, body, 0, len(body))],
    )
    assert out["truncated"] and replay_bytes(out) <= SEARCH_BYTES
    [hit] = out["hits"]
    assert "孤舟" in hit["text"] == body[hit["start"] : hit["end"]]
    direct = read(
        version, body, len(body), dict(start=hit["start"], length=len(hit["text"]))
    )
    assert hit["citation_id"] == direct["citation_id"]


@pytest.mark.parametrize("modes", [("hybrid", "exact"), ("hybrid", "exact", "hybrid")])
def test_parallel_search_fits_flash_replay(modes):
    from app.infrastructure.deepseek import DeepSeekConfig, DeepSeekModelAdapter

    counter = DeepSeekModelAdapter(
        None, DeepSeekConfig(api_key="offline"), reserve=None, site_flash=True
    )
    body = ("关陇集团的历史与背景。" + "原文" * 95) * 60
    version = VERSION.model_copy(update={"length": len(body), "chapters": []})

    class LongStore(Store):
        async def published_length(self, *args):
            return len(body)

        async def document(self, *args):
            return version, body, None

    class ParallelModel(Model):
        count_input_tokens = counter.count_input_tokens

        async def invoke(self, request, **kwargs):
            response = await super().invoke(request, **kwargs)
            if not response.message.tool_calls:
                return response
            calls = tuple(
                ModelToolCall(
                    provider_call_id=str(i),
                    name="book__search",
                    arguments=dict(query=query, mode=mode, limit=10),
                )
                for i, (mode, query) in enumerate(
                    zip(modes, ("关陇集团", "关陇", "历史"))
                )
            )
            return response.model_copy(
                update={"message": ModelMessage(role="assistant", tool_calls=calls)}
            )

    async def execute():
        runtime = memory_runtime()
        store = LongStore()
        flow = ReadingWorkflow(
            ReadingService(store, Library(store, None)),
            AgentRunner(graph=REACT, host=AgentExecutionFactory(runtime=runtime)),
            model,
            "deepseek-flash",
        )
        q = question(question="什么是关陇集团", position=anchor(len(body), len(body)))
        return await RunService(runtime=runtime).run(workflow=flow, input=snapshot(q))

    model = ParallelModel()
    result = asyncio.run(execute())
    assert isinstance(result, RunCompleted)
    assert len(model.requests) == 2, result.output
    request = model.requests[-1]
    assert counter.count_input_tokens(request).tokens <= 16000
    outputs = [
        json.loads(m.content)["output"] for m in request.messages if m.role == "tool"
    ]
    assert tuple(o["mode"] for o in outputs) == modes
    for output in outputs:
        assert output["hits"] and output["truncated"]
        for hit in output["hits"]:
            assert hit["text"] == body[hit["start"] : hit["end"]]
            assert hit["citation_id"] in {e.citation_id for e in result.output.evidence}


def test_progress_fallback_answers_from_model_knowledge():
    class StalledModel(Model):
        async def invoke(self, request, *, timeout_seconds, on_text=None):
            self.requests.append(request)
            usage = ModelUsage(total_tokens=500)
            if request.tools:
                return ModelResponse(
                    finish_reason=FinishReason.TOOL_CALLS,
                    usage=usage,
                    message=ModelMessage(
                        role="assistant",
                        tool_calls=(
                            ModelToolCall(
                                provider_call_id="p",
                                name="book__search",
                                arguments={"query": "不存在", "mode": "exact"},
                            ),
                        ),
                    ),
                )
            return ModelResponse(
                finish_reason=FinishReason.STOP,
                usage=usage,
                message=ModelMessage(
                    role="assistant",
                    content="书中没有直接依据，以下基于通用知识回答。",
                ),
            )

    async def execute():
        runtime = memory_runtime()
        store = Store()
        flow = ReadingWorkflow(
            ReadingService(store, Library(store, None)),
            AgentRunner(graph=REACT, host=AgentExecutionFactory(runtime=runtime)),
            model,
            "offline",
        )
        return await RunService(runtime=runtime).run(
            workflow=flow, input=snapshot(question())
        )

    model = StalledModel()
    result = asyncio.run(execute())
    assert isinstance(result, RunCompleted)
    assert not isinstance(result.output, AgentStopped)
    assert result.output.answer.startswith("书中没有直接依据")
    assert result.output.usage.steps == 3
    assert len(model.requests) == 3
    assert model.requests[-1].tools == ()
    assert any(
        m.role == "user" and "本轮检索已达到进展限制" in m.content
        for m in model.requests[-1].messages
    )


@pytest.mark.parametrize(
    "fault", ["above_target", "oversize", "revoked", "invalid_arguments"]
)
def test_guardrails(fault):
    class GuardModel(Model):
        def count_input_tokens(self, request):
            if request.messages[-1].role == "tool":
                if fault == "above_target":
                    return InputTokenCount(tokens=18000, precision="exact")
                if fault == "oversize":
                    return InputTokenCount(tokens=30000, precision="exact")
            return super().count_input_tokens(request)

        async def invoke(self, request, **kwargs):
            result = await super().invoke(request, **kwargs)
            if fault == "invalid_arguments" and result.message.tool_calls:
                result.message.tool_calls[1].arguments["book_id"] = "other"
            return result

    class GuardStore(Store):
        async def published_length(self, *args):
            if fault == "revoked" and model.requests:
                raise PermissionError()
            return await super().published_length(*args)

    async def execute():
        runtime = memory_runtime()
        store = GuardStore()
        flow = ReadingWorkflow(
            ReadingService(store, Library(store, None)),
            AgentRunner(graph=REACT, host=AgentExecutionFactory(runtime=runtime)),
            model,
            "offline",
        )
        return await RunService(runtime=runtime).run(
            workflow=flow, input=snapshot(question())
        )

    model = GuardModel()
    result = asyncio.run(execute())
    if fault == "above_target":
        assert isinstance(result, RunCompleted)
        assert len(model.requests) == 2
        assert not isinstance(result.output, AgentStopped)
        return
    if fault == "invalid_arguments":
        assert isinstance(result, RunCompleted)
        replies = [
            json.loads(m.content)
            for m in model.requests[-1].messages
            if m.role == "tool"
        ]
        assert replies[1] == {"error_code": "TOOL_SCHEMA_VIOLATION"}
        return
    assert len(model.requests) == 1
    if fault == "oversize":
        assert isinstance(result, RunCompleted) and isinstance(
            result.output, AgentStopped
        )
        assert result.output.reason == AgentStopReason.CONTEXT_LIMIT
    else:
        assert isinstance(result, RunFailed)


@pytest.mark.parametrize("cut", [1, 2, 4])
def test_takeover(monkeypatch, cut):
    async def exercise():
        runtime = memory_runtime()
        service = RunService(runtime=runtime)
        model = Model()

        def workflow(cls):
            store = Store()
            return cls(
                ReadingService(store, Library(store, None)),
                AgentRunner(graph=REACT, host=AgentExecutionFactory(runtime=runtime)),
                model,
                "offline",
            )

        class Break(Exception):
            pass

        class Interrupted(ReadingWorkflow):
            async def run(self, input, *, context):
                try:
                    return await super().run(input, context=context)
                except Break:
                    raise asyncio.CancelledError() from None

        save = AgentCheckpointer._save

        async def fail(self, p):
            await save(self, p)
            if p.step == cut and not p.pending and not p.model_inflight:
                raise Break

        with monkeypatch.context() as patch:
            patch.setattr(AgentCheckpointer, "_save", fail)
            with pytest.raises(asyncio.CancelledError):
                await service.run(
                    workflow=workflow(Interrupted),
                    input=snapshot(question()),
                    options=RunOptions(run_id="r"),
                )
        result = await service.resume(run_id="r", workflow=workflow(ReadingWorkflow))
        assert isinstance(result, RunCompleted) and result.output.answer == "已读"
        assert result.output.run_id == "r"
        assert [(e.start, e.end) for e in result.output.evidence] == [(0, 6)]
        assert len(model.requests) == 2
        assert "秘密" not in model.requests[-1].model_dump_json()
        outputs = [
            json.loads(m.content)["output"]
            for m in model.requests[-1].messages
            if m.role == "tool"
        ]
        assert (
            outputs[1]["text"] == BODY[:6] and outputs[2]["hits"][0]["match_start"] == 2
        )

    asyncio.run(exercise())


@pytest.mark.parametrize("use_web", [True, False])
async def test_web_search_is_opt_in_and_sources_are_separate(use_web):
    import httpx
    from pydantic import SecretStr
    from app.infrastructure.bocha import Bocha
    from app.reading.tasks import ReadingTask
    from app.reading.models import InvalidReading

    class Sessions(Store):
        async def history(self, *args):
            return []

    sent = []

    def handler(req):
        assert req.url == "https://api.bochaai.com/v1/web-search"
        assert req.headers["Authorization"] == "Bearer test-key"
        sent.append(json.loads(req.content))
        return httpx.Response(
            200,
            json={
                "code": 200,
                "data": {
                    "webPages": {
                        "value": [
                            {
                                "url": "javascript:alert(1)",
                                "name": "bad",
                                "snippet": "bad",
                            },
                            {
                                "url": "https://example.org/history",
                                "name": "History",
                                "summary": "Web excerpt",
                            },
                        ]
                    }
                },
            },
        )

    class WebAgent(Model):
        async def invoke(self, request, **kwargs):
            if not self.requests and use_web:
                assert not sent
                assert "web__search" in {t.name for t in request.tools}
                self.requests.append(request)
                return ModelResponse(
                    finish_reason=FinishReason.TOOL_CALLS,
                    usage=ModelUsage(total_tokens=100),
                    message=ModelMessage(
                        role="assistant",
                        tool_calls=tuple(
                            ModelToolCall(
                                provider_call_id=str(i),
                                name="web__search",
                                arguments=args,
                            )
                            for i, args in enumerate([{"query": "private"}, {"query": "private"}, {}])
                        ),
                    ),
                )
            if use_web and len(self.requests) == 1:
                assert "Web excerpt" in request.model_dump_json()
                assert "TOOL_SCHEMA_VIOLATION" in request.model_dump_json()
                self.requests.append(request)
                return ModelResponse(
                    finish_reason=FinishReason.TOOL_CALLS,
                    usage=ModelUsage(total_tokens=100),
                    message=ModelMessage(
                        role="assistant",
                        tool_calls=(
                            ModelToolCall(
                                provider_call_id="read",
                                name="book__read",
                                arguments={"start": 0},
                            ),
                        ),
                    ),
                )
            return await super().invoke(request, **kwargs)

    model = WebAgent()
    runtime = memory_runtime()
    store = Sessions()
    service = ReadingService(store, Library(store, None))
    flow = ReadingWorkflow(
        service,
        AgentRunner(graph=REACT, host=AgentExecutionFactory(runtime=runtime)),
        model,
        "deepseek-flash",
    )
    searcher = Bocha(SecretStr("test-key"), httpx.MockTransport(handler))
    from dataclasses import replace

    definition = ReadingTask(service, replace(flow, web_search=searcher))
    task = SimpleNamespace(user_id="u", input=question().model_dump())
    await definition.prepare_input(task)
    assert not sent
    with pytest.raises(ValidationError):
        question(web_query="public")
    task.input = question(reading_scope="FULL_BOOK", web_query="public").model_dump()
    with pytest.raises(InvalidReading):
        await ReadingTask(service, flow).authorize(task)
    await definition.authorize(task)
    frozen = await definition.prepare_input(task)
    assert not sent
    result = await RunService(runtime=runtime).run(
        workflow=definition.workflow, input=frozen
    )
    assert isinstance(result, RunCompleted), result
    assert "Web excerpt" not in model.requests[0].model_dump_json()
    assert "public" not in model.requests[0].model_dump_json()
    assert result.output.web_used is use_web
    assert result.output.evidence
    if not use_web:
        assert not sent and result.output.web_sources is None
        assert result.output.web_queries == ()
        return
    assert sent == [dict(query="private", summary=True, count=5)]
    assert len(model.requests) == 3
    task.run_id = result.run_id
    delivered = await definition.validate_output(task, result.output)
    assert delivered["web_sources"] == [
        {"title": "History", "url": "https://example.org/history"}
    ]
    assert delivered["web_queries"] == ["private"]
    assert delivered["citations"] == []


@pytest.mark.parametrize("status,expected", [(200, []), (429, None), (500, None)])
async def test_web_unavailable(status, expected):
    import httpx
    from pydantic import SecretStr
    from app.infrastructure.bocha import Bocha

    transport = httpx.MockTransport(
        lambda req: httpx.Response(
            status, json={"code": 200, "data": {"webPages": {"value": []}}}
        )
    )
    assert await Bocha(SecretStr("secret"), transport)("keyword") == expected
