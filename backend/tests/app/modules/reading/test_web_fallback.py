import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from ai_read_harness.checkpoints.state import AgentState
from ai_read_harness.context.budget import TokenUsage
from ai_read_harness.run.context import RunContext
from ai_read_harness.run.exceptions import RunLeaseLost
from langgraph.checkpoint.memory import InMemorySaver

from app.bootstrap.registry import build_reading_runner
from app.core.settings import LLMSettings, WebSearchSettings, settings
from app.gateway.schemas.reading import TurnResponse
from app.infra.llm.deepseek import DeepSeekModelAdapter
from app.infra.retrieval.vector import RetrievedChunk
from app.infra.web_search.tavily import TavilySearch, WebHit, WebSearchResult
from app.modules.reading.citations import EvidenceTable, resolve_citation
from app.modules.reading.context.budget import ReadingModelBudget
from app.modules.reading.context.providers import ReadingScope, reading_scope
from app.modules.reading.contracts import AnswerDraft
from app.modules.reading.retrieval import HybridSearchResult, RankedEvidence
from app.modules.reading.service import ReadingTurn
from app.modules.reading.state import CompletedTurn
from app.modules.reading.workflows.grounded_qa import (
    INSUFFICIENT_EVIDENCE,
    answer_question,
    build_reading_callbacks,
)
from app.modules.reading.workflows.web_fallback import WebFallback
from app.modules.runs.execution import RunExecution


@pytest.mark.parametrize(
    ("status_code", "payload", "outcome"),
    [
        (200, {"results": []}, "empty"),
        (200, {"results": None}, "invalid_response"),
        (429, {}, "rate_limited"),
        (503, {}, "unavailable"),
    ],
)
async def test_tavily_normalizes_responses(status_code, payload, outcome):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(status_code, json=payload)
        )
    ) as http:
        result = await TavilySearch(http, "test-key", 2).search("庄子 逍遥")
    assert result == WebSearchResult(status=outcome)


async def test_tavily_requests_snippets_and_bounds_valid_results():
    def respond(request):
        assert request.url == httpx.URL("https://api.tavily.com/search")
        assert request.headers["Authorization"] == "Bearer test-key"
        assert json.loads(request.content) == {
            "query": "庄子 逍遥",
            "search_depth": "basic",
            "max_results": 2,
            "include_answer": False,
            "include_raw_content": False,
        }
        rows = [
            {"url": url, "title": "标题", "content": "摘" * 1100}
            for url in (
                "javascript:alert(1)",
                "https://foo:bar@example.org/",
                "https://example.org/?a=1#intro",
                "https://example.org/?a=1#after",
                "https://example.org/other",
                "https://example.org/third",
            )
        ]
        return httpx.Response(200, json={"results": rows})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        result = await TavilySearch(http, "test-key", 2).search("庄子 逍遥")
    assert result.status == "found"
    assert [str(hit.url) for hit in result.hits] == [
        "https://example.org/?a=1",
        "https://example.org/other",
    ]
    assert all(len(hit.text) == 1000 for hit in result.hits)


def test_web_search_changes_config_version_without_fingerprinting_credentials():
    llm = settings.llm.model_copy(update={"reading_agent_enabled": True})

    def version(**web):
        config = settings.model_copy(
            update={"llm": llm, "web_search": WebSearchSettings(**web)}
        )
        return build_reading_runner(config)[1]

    assert version() == version(READING_WEB_SEARCH_MAX_RESULTS=5)
    enabled = dict(READING_WEB_SEARCH_ENABLED=True, TAVILY_API_KEY="key")
    assert version(**enabled) != version()
    assert version(**{**enabled, "TAVILY_API_KEY": "rotated"}) == version(**enabled)
    assert version(**enabled, READING_WEB_SEARCH_MAX_RESULTS=5) != version(**enabled)


@pytest.mark.parametrize(
    "question,expected_calls",
    [
        ("《庄子》在第几页？", 0),
        ("请用 test@example.com 查庄子", 0),
        ("“这是引用的稿件” 庄子如何理解逍遥？", 1),
        ("庄子如何理解逍遥？", 1),
    ],
)
async def test_query_uses_only_keywords_explicit_in_current_question(
    question, expected_calls
):
    model = SimpleNamespace(
        complete=AsyncMock(return_value='{"query":"庄子 内部引文"}')
    )
    fallback = WebFallback(
        SimpleNamespace(ensure_active=AsyncMock()),
        AsyncMock(),
        AsyncMock(),
        ReadingModelBudget(model, None, (60, 30, 10)),
        1,
    )
    assert await fallback.public_query(question, TokenUsage()) is None
    assert model.complete.await_count == expected_calls
    if expected_calls:
        assert "这是引用的稿件" not in model.complete.call_args.args[1]


class CheckpointStore:
    def __init__(self):
        self.run = SimpleNamespace(
            id=uuid4(),
            attempt=1,
            checkpoint_revision=0,
            checkpoint=AgentState().model_dump(mode="json"),
        )
        self.cancellation_pending = AsyncMock(return_value=False)

    async def save_checkpoint(self, run_id, attempt, revision, state):
        assert (run_id, attempt, revision) == (
            self.run.id,
            self.run.attempt,
            self.run.checkpoint_revision,
        )
        self.run.checkpoint = state.model_dump(mode="json")
        self.run.checkpoint_revision += 1
        return self.run.checkpoint_revision


@pytest.mark.parametrize("graph", [False, True], ids=["direct", "langgraph"])
@pytest.mark.parametrize(
    "case",
    [
        "empty",
        "unsupported",
        "interrupted",
        "sufficient",
        "degraded",
        "anchored",
        "rate_limited",
    ],
)
async def test_reading_run_web_fallback_and_checkpoint_replay(graph, case):
    store = CheckpointStore()
    scope = ReadingScope(
        "reader",
        uuid4(),
        uuid4(),
        "book",
        (datetime.now(UTC), "idx"),
        "v1",
        None,
        str(store.run.id),
        requested_anchor=case == "anchored",
    )
    original = RetrievedChunk("book", 0, 1.0, "章中短句", (), None, None, 0, 4)
    hits = (
        ()
        if case in {"empty", "interrupted", "anchored", "rate_limited"}
        else (RankedEvidence(original, 1, None, 1.0),)
    )
    retrieve = AsyncMock(
        return_value=HybridSearchResult(
            "book",
            scope.index_version,
            hits,
            ("keyword",) if case == "degraded" else (),
            "disabled",
            None,
        )
    )
    web = WebSearchResult(
        status="found",
        hits=(WebHit(title="网页标题", url="https://example.org/a", text="网页摘要"),),
    )
    search = (
        AsyncMock(side_effect=RunLeaseLost())
        if case == "interrupted"
        else AsyncMock(
            return_value=WebSearchResult(status="rate_limited")
            if case == "rate_limited"
            else web,
        )
    )
    verify_book = AsyncMock()
    interrupted_after_result = False

    async def complete(system, user, *, stage, **options):
        nonlocal interrupted_after_result
        data = json.loads(user)
        if stage == "web_query":
            assert tuple(data) == ("question",)
            return '{"query":"庄子 逍遥"}'
        ids = [entry["id"] for entry in data["evidence"]]
        if any(entry.get("source") == "web" for entry in data["evidence"]):
            assert "外部背景" in system
            if not interrupted_after_result:
                interrupted_after_result = True
                raise RunLeaseLost()
        elif case != "sufficient":
            return '{"status":"insufficient_evidence","paragraphs":[]}'
        return json.dumps(
            {
                "status": "answered",
                "paragraphs": [{"text": "解释", "citation_ids": ids}],
            }
        )

    plan_http = httpx.MockTransport(
        lambda _: httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": "完成"}}],
                "usage": {"total_tokens": 10},
            },
        )
    )
    chat = SimpleNamespace(complete=AsyncMock(side_effect=complete))
    _, generate = build_reading_callbacks(chat, AsyncMock(return_value=None))
    saver = InMemorySaver() if graph else None

    async def run(http):
        execution = RunExecution(
            store,
            store.run,
            RunContext("reading", scope.run_id, None, "v1", attempt=store.run.attempt),
        )

        from ai_read_harness.agent import AgentCompleted, AgentUsage

        from app.modules.reading.workflows.agent_qa import supplement_reading_evidence

        agent = DeepSeekModelAdapter(
            http,
            LLMSettings(
                DEEPSEEK_API_KEY="fake", DEEPSEEK_BASE_URL="https://api.deepseek.com"
            ),
        )

        async def plan(*, input, config, dependencies, execution):
            from ai_read_harness.models import ModelMessage, ModelRequest

            request = ModelRequest(
                model=config.model_settings.model,
                max_output_tokens=config.model_settings.max_output_tokens,
                messages=(ModelMessage(role="user", content=input.task),),
            )
            for check in dependencies.checks:
                await check.check(execution.context, request)
            response = await dependencies.model.invoke(
                request, timeout_seconds=config.model_timeout_seconds
            )
            return AgentCompleted(
                answer=response.message.content,
                usage=AgentUsage(
                    steps=1,
                    reported_tokens=response.usage.total_tokens,
                    unknown_usage_steps=0,
                ),
            )

        async def supplement(question, history, load, usage):
            return await supplement_reading_evidence(
                question,
                history,
                load,
                usage,
                execution=execution,
                model=agent,
                model_name="deepseek-v4-flash",
                max_total_tokens=None,
                retrieve=retrieve,
                runner=SimpleNamespace(run=plan),
                agent_execution=SimpleNamespace(context=execution.context),
            )

        return await answer_question(
            "庄子如何理解逍遥？",
            (),
            turn_id=scope.turn_id,
            book_id="book",
            expected_version=scope.index_version,
            retrieve=retrieve,
            generate=generate,
            rewrite=None,
            supplement=supplement,
            graph_saver=saver,
            finalize=WebFallback(
                execution,
                search,
                verify_book,
                ReadingModelBudget(chat, None, (60, 30, 10)),
                1,
            ),
        )

    token = reading_scope.set(scope)
    try:
        async with httpx.AsyncClient(transport=plan_http) as http:
            if case in {"empty", "unsupported", "interrupted"}:
                with pytest.raises(RunLeaseLost):
                    await run(http)
                store.run.attempt += 1
            turn = await run(http)
    finally:
        reading_scope.reset(token)

    if case in {"empty", "unsupported", "interrupted", "rate_limited"}:
        search.assert_awaited_once_with("庄子 逍遥")
        verify_book.assert_awaited_once()
        assert store.run.checkpoint["pending_tool"] is None
    else:
        search.assert_not_awaited()
    restored = CompletedTurn.model_validate_json(turn.model_dump_json())
    response = TurnResponse.from_turn(
        ReadingTurn(
            restored,
            tuple(
                resolve_citation(citation, scope.index_version)
                for citation in restored.citation_check.citations
            ),
        )
    ).model_dump(mode="json")
    if case in {"empty", "unsupported"}:
        assert response["status"] == "answered"
        assert response["citations"][0]["url"] == "https://example.org/a"
        assert response["citations"][0]["citation_id"] == ("C2" if hits else "C1")
        if hits:
            assert response["citations"][1]["location"] == "passage"
    elif case == "sufficient":
        assert response["status"] == "answered"
        assert response["citations"][0]["location"] == "passage"
    else:
        assert response["status"] == "insufficient_evidence"
        assert response["citations"] == []


async def test_budget_omission_does_not_trigger_web_search():
    table = EvidenceTable(uuid4(), ())
    scope = ReadingScope(
        "reader",
        uuid4(),
        uuid4(),
        "book",
        (datetime.now(UTC), "idx"),
        "v1",
        None,
        "run",
    )
    store = CheckpointStore()
    execution = RunExecution(store, store.run, RunContext("reading", "run", None, "v1"))
    search = AsyncMock()
    draft = AnswerDraft(
        table.id, INSUFFICIENT_EVIDENCE, insufficient_reason="evidence_over_budget"
    )
    fallback = WebFallback(
        execution,
        search,
        AsyncMock(),
        ReadingModelBudget(AsyncMock(), None, (60, 30, 10)),
        1,
    )
    token = reading_scope.set(scope)
    try:
        assert await fallback(
            "庄子 逍遥", (), table, AsyncMock(return_value=draft), TokenUsage()
        ) == (table, draft)
    finally:
        reading_scope.reset(token)
    search.assert_not_awaited()


async def test_reading_agent_disconnected_before_any_work():
    from app.modules.reading.workflows.agent_qa import (
        ReadingAgentUnavailable,
        supplement_reading_evidence,
    )

    load = AsyncMock()
    with pytest.raises(ReadingAgentUnavailable) as err:
        await supplement_reading_evidence(
            "question",
            (),
            load,
            TokenUsage(),
            execution=None,
            model=None,
            model_name="m",
            max_total_tokens=None,
            retrieve=AsyncMock(),
        )
    assert err.value.code == "READING_AGENT_NOT_CONNECTED"
    load.assert_not_awaited()
