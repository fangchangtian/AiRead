import json
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver

from ai_read_harness.exceptions import CheckpointError, TokenLimitExceeded
from ai_read_harness.models.exceptions import LLMRateLimitError, LLMTimeoutError
from ai_read_harness.context.compressor.strategies.extractive import extract_summary
from ai_read_harness.models import InputTokenCount
from app.core.exceptions import DependencyUnavailable
from app.gateway.http import install_api
from app.bootstrap.registry import build_reading_runner
from app.core.settings import LLMSettings, settings
from app.infra.llm.deepseek import DeepSeekReadingChat
from app.modules.books.exceptions import BookNotReady
from app.modules.reading.contracts import ( ReadingModelInvalidOutput, ReadingModelUnavailable,
)
from app.modules.reading.citations import Citation, EvidenceTable, resolve_citation
from app.modules.reading.context.providers import ReadingScope, reading_scope
from app.modules.reading.context.strategy import ReadingSelectionBudget, prepare_answer_context
from app.modules.reading.workflows.grounded_qa import INSUFFICIENT_EVIDENCE, build_reading_callbacks
from app.gateway.routers.reading import router
from app.gateway.schemas.reading import TurnResponse
from app.modules.reading.service import ReadingService, ReadingSessionNotFound, ReadingTurn, ReadingTurnTimeout
from app.modules.reading.repository import ReadingSession
from app.modules.reading.state import (
    CompletedTurn,
    ReadingCheckpoints,
    ReadingStateUnavailable,
    ReadingStateWriteFailed,
)
from app.modules.reading.retrieval import HybridSearchResult, RankedEvidence
from app.infra.retrieval.vector import RetrievedChunk


def evidence():
    first = Citation(
        citation_id="C1", book_id="book", ord=1, text="逍遥游", heading_path=(),
        page_start=1, page_end=1, char_start=0, char_end=3,
    )
    oversized = first.model_copy(update={"citation_id": "C2", "text": "原" * 8001})
    return EvidenceTable(uuid4(), (first, oversized))


def output(text="解释", ids=("C1",)):
    return json.dumps({"status": "answered", "paragraphs": [{"text": text, "citation_ids": ids}]})


@pytest.mark.parametrize("case", [
    "fits", "unknown", "tight", "tight_correction", "stale", "ambiguous", "other_book", "oversized",
])
async def test_previous_chapter_on_model_wire(case, monkeypatch):
    version = (datetime.now(timezone.utc), "current")
    current = evidence().entries[0].model_copy(update={"index_version": version})
    table = EvidenceTable(uuid4(), (current,))
    path = ("历史章节", "上轮引用")
    old = current.model_copy(update={
        "citation_id": "C9", "heading_path": ("长" * 300,) if case == "oversized" else path,
        "book_id": "other" if case == "other_book" else "book",
        "index_version": (version[0], "old") if case == "stale" else version,
    })
    old_entries = (old,)
    if case == "ambiguous":
        old_entries += (old.model_copy(update={"citation_id": "C8", "heading_path": ("另一章",)}),)
    previous = EvidenceTable(uuid4(), old_entries)
    turn = CompletedTurn(turn_id=uuid4(), question="上一问", answer="上一答", evidence_count=len(old_entries),
                         citation_check=previous.validate(previous.id, [c.citation_id for c in old_entries]))
    sent = []

    def respond(request):
        sent.append(json.loads(json.loads(request.content)["messages"][1]["content"]))
        content = output(ids=("C9",)) if len(sent) == 1 else output()
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]})

    scope = reading_scope.set(ReadingScope("reader", uuid4(), uuid4(), "book", version, "v1", None, "run"))
    try:
        if case == "fits":
            context = await prepare_answer_context(
                "他为何改变看法？", (turn,), table, AsyncMock(return_value=None), None,
                ReadingSelectionBudget(limit=4000, count=len),
            )
            chapter, = [item for item in context.selected if item.kind == "previous_citation_chapter"]
            assert chapter.source_id == str(turn.turn_id)
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            chat = DeepSeekReadingChat(client, LLMSettings(DEEPSEEK_API_KEY="fake"))
            if case == "unknown":
                monkeypatch.setattr(chat, "context_window_tokens", lambda: None)
            elif case in {"tight", "tight_correction"}:
                def count(system, user, **options):
                    data = json.loads(user)
                    chapter_fits = case == "tight_correction" and "上一份输出" not in system
                    cost = 101 if "previous_citation_chapter" in data and not chapter_fits else 90
                    return InputTokenCount(tokens=cost, precision="exact")

                monkeypatch.setattr(chat, "context_window_tokens", lambda: 2048 + 100)
                monkeypatch.setattr(chat, "count_input_tokens", count)
            _, generate = build_reading_callbacks(chat, AsyncMock(return_value=None))
            draft = await generate("他为何改变看法？", (turn,), table)
    finally:
        reading_scope.reset(scope)
    assert len(sent) == 2 and draft.citation_numbers == ("C1",)
    for index, data in enumerate(sent):
        assert data["evidence"] == [{"id": "C1", "text": current.text}]
        if case in {"fits", "unknown"} or (case == "tight_correction" and index == 0):
            assert data["previous_citation_chapter"] == list(path)
        else:
            assert "previous_citation_chapter" not in data


async def test_followup_and_corrective_retry_share_only_visible_evidence():
    table = evidence()
    history = (CompletedTurn(
        turn_id=uuid4(), question="何为逍遥？", answer="前一轮回答",
        citation_check=table.validate(table.id, ("C1",)), evidence_count=1,
    ),)
    model = SimpleNamespace(complete=AsyncMock(side_effect=[
        "庄子逍遥游的原文", output(ids=("C2",)), output(),
    ]))
    policy = AsyncMock(return_value={"guidance_style": "analogy", "logical_rigor": []})
    rewrite, generate = build_reading_callbacks(model, policy)
    assert await rewrite("何为逍遥？", ()) == "何为逍遥？"
    assert await rewrite("原文在哪？", history) == "庄子逍遥游的原文"
    assert json.loads(model.complete.call_args.args[1])["history"][0]["question"] == "何为逍遥？"
    draft = await generate("原文在哪？", history, table)
    assert draft.evidence_id == table.id
    assert draft.text == "解释 [C1]"
    assert draft.answer_format == "markdown"
    assert draft.citation_numbers == ("C1",)
    calls = model.complete.call_args_list
    assert [call.kwargs["stage"] for call in calls] == ["rewrite", "generate", "correct"]
    assert ["Markdown" in call.args[0] for call in calls] == [False, True, True]
    assert calls[1].args[1] == calls[2].args[1]
    data = json.loads(calls[1].args[1])
    assert data["policy"]["guidance_style"] == "analogy"
    assert data["policy"]["logical_rigor"] == "high"
    assert [item["id"] for item in data["evidence"]] == ["C1"]


@pytest.mark.parametrize("text", ["- 一项", "> 引文", "## 对比\n\n| 甲 | 乙 |\n| --- | --- |\n| 一 | 二 |"])
async def test_markdown_blocks_keep_citations_outside(text):
    model = SimpleNamespace(complete=AsyncMock(return_value=output(text)))
    _, generate = build_reading_callbacks(model, AsyncMock(return_value=None))
    draft = await generate("如何理解？", (), evidence())
    assert draft.text == text + "\n\n[C1]"
    assert draft.answer_format == "markdown"


async def test_token_selection_bypasses_character_limits_and_pins_evidence_for_correction():
    table = evidence()
    visible = table.entries[1].model_copy(update={"ord": 2, "char_end": 8001})
    duplicate = visible.model_copy(update={"citation_id": "C3"})
    table = replace(table, entries=(table.entries[0], visible, duplicate))
    history = (CompletedTurn(
        turn_id=uuid4(), question="旧问题", answer="历史" * 3000,
        citation_check=table.validate(table.id, ("C1",)), evidence_count=1,
    ),)

    def count(system, user, **options):
        assert options == {"max_tokens": 2048, "json_object": True}
        data = json.loads(user)
        tokens = 30 + sum(91 if ref["id"] == "C1" else 61 for ref in data["evidence"])
        tokens += 28 * len(data["history"]) + (10 if "上一份输出" in system else 0)
        return InputTokenCount(tokens=tokens, precision="exact")

    model = SimpleNamespace(
        context_window_tokens=lambda: 2048 + 120, count_input_tokens=count,
        complete=AsyncMock(side_effect=[output(ids=("C1",)), output(ids=("C2",))]),
    )
    _, generate = build_reading_callbacks(model, AsyncMock(return_value=None))
    draft = await generate("原文在哪？", history, table)
    first, correction = (json.loads(call.args[1]) for call in model.complete.await_args_list)
    assert first["evidence"] == correction["evidence"] == [{"id": "C2", "text": visible.text}]
    assert first["history"] == [{"question": "旧问题", "answer": history[0].answer}]
    assert correction["history"] == []
    assert draft.citation_numbers == ("C2",)


@pytest.mark.parametrize("persistent", [False, True])
async def test_extractive_history_fits_real_wire_budget_and_remains_separate_from_citations(persistent):
    table = evidence()
    version = (datetime.now(timezone.utc), "index")
    table = replace(table, entries=tuple(entry.model_copy(update={"index_version": version})
                                         for entry in table.entries))
    older = ("齐物论中的成心指什么？", "只引用当前书的原文。", "成心与是非的关系待确认。")
    recent = ("谈到了逍遥吗？", "先读哪段？", "这段如何理解？")
    history = tuple(CompletedTurn(
        turn_id=uuid4(), question=question, answer=("较早解释" * 900 if index < len(older) else "近期答复"),
        citation_check=table.validate(table.id, ("C1",)), evidence_count=1,
    ) for index, question in enumerate((*older, *recent)))
    answers = iter(("齐物论 成心", output(ids=("C2",)), output()))
    sent = []

    def respond(request):
        wire = json.loads(request.content)
        messages = wire["messages"]
        count = chat.count_input_tokens(messages[0]["content"], messages[1]["content"], max_tokens=wire["max_tokens"],
                                       json_object="response_format" in wire)
        assert count.tokens == len(request.content) + 64
        assert count.tokens + wire["max_tokens"] <= chat.context_window_tokens()
        sent.append((wire, count))
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": next(answers)}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        chat = DeepSeekReadingChat(client, LLMSettings(DEEPSEEK_API_KEY="fake", READING_CONTEXT_WINDOW_TOKENS=4300))
        memory = None
        if persistent:
            cached = extract_summary(tuple((str(turn.turn_id), turn.question) for turn in history[:3]))
            memory = SimpleNamespace(read_summary=AsyncMock(return_value=cached))
        rewrite, generate = build_reading_callbacks(chat, AsyncMock(return_value=None), memory=memory)
        assert "成心" in await rewrite("前面那个概念，原文在哪？", history)
        draft = await generate("前面那个概念，原文在哪？", history, table)
        if persistent:
            memory.read_summary.assert_awaited_once_with(history, book_id="book", index_version=version)

    rewritten, first, correction = [json.loads(wire["messages"][1]["content"]) for wire, _ in sent]
    for payload in (rewritten, first, correction):
        summary = payload["history_summary"]
        assert summary["covered_turn_count"] == 3
        assert summary["covered_through_turn_id"] == str(history[2].turn_id)
        assert {item["text"] for item in summary["excerpts"]} == set(older)
        assert {item["turn_id"] for item in summary["excerpts"]} == {str(turn.turn_id) for turn in history[:3]}
        assert [item["question"] for item in payload["history"]] == list(recent)
    assert first["evidence"] == correction["evidence"] == [{"id": "C1", "text": table.entries[0].text}]
    assert table.validate(draft.evidence_id, draft.citation_numbers).citations == table.entries[:1]
    expanded = {**first, "history": [{"question": turn.question, "answer": turn.answer} for turn in history]}
    del expanded["history_summary"]
    wire, compressed = sent[1]
    raw = chat.count_input_tokens(wire["messages"][0]["content"], json.dumps(expanded, ensure_ascii=False),
                                  max_tokens=2048, json_object=True)
    assert compressed.tokens < raw.tokens
    assert resolve_citation(table.entries[0], None).location == "unavailable"


@pytest.mark.parametrize("window", [2048 + 20, 2048 + 40, 2048 + 85])
async def test_reading_budget_distinguishes_required_context_evidence_and_correction(window):
    table = evidence()

    def count(system, user, **options):
        return InputTokenCount(
            tokens=30 + 50 * len(json.loads(user)["evidence"]) + (10 if "上一份输出" in system else 0),
            precision="exact",
        )

    model = SimpleNamespace(context_window_tokens=lambda: window, count_input_tokens=count,
                            complete=AsyncMock(return_value=output(ids=("C9",))))
    _, generate = build_reading_callbacks(model, AsyncMock(return_value=None))
    if window == 2048 + 40:
        assert (await generate("原文在哪？", (), table)).text == INSUFFICIENT_EVIDENCE
    else:
        with pytest.raises(ReadingModelInvalidOutput):
            await generate("原文在哪？", (), table)
    assert model.complete.await_count == int(window == 2048 + 85)


@pytest.mark.parametrize("stage", ["rewrite", "generate", "correct"])
async def test_reading_adapter_counts_the_actual_encoded_payload(stage):
    options = {"max_tokens": 64, "json_object": stage != "rewrite"}

    async def send(request):
        payload = json.loads(request.content)
        assert payload.get("response_format") == ({"type": "json_object"} if stage != "rewrite" else None)
        assert payload["messages"] == [{"role": "system", "content": "系统"}, {"role": "user", "content": "原文"}]
        assert chat.count_input_tokens("系统", "原文", **options).tokens == len(request.content) + 64
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": output()}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        chat = DeepSeekReadingChat(client, LLMSettings(DEEPSEEK_API_KEY="fake"))
        assert await chat.complete("系统", "原文", stage=stage, timeout=1, **options) == output()


def test_reading_config_version_changes_when_token_selection_is_disabled():
    config = settings.model_copy(deep=True)
    config.llm.reading_context_token_selection_enabled = True
    _, enabled = build_reading_runner(config)
    config.llm.reading_context_token_selection_enabled = False
    _, disabled = build_reading_runner(config)
    config.llm.reading_context_token_selection_enabled = True
    assert enabled != disabled
    assert build_reading_runner(config)[1] == enabled


def test_reading_agent_backend_changes_config_version_only_when_enabled():
    config = settings.model_copy(deep=True)
    config.llm.reading_agent_enabled = False
    config.llm.reading_agent_backend = "loop"
    _, disabled = build_reading_runner(config)
    config.llm.reading_agent_backend = "langgraph"
    assert build_reading_runner(config)[1] == disabled

    config.llm.reading_agent_enabled = True
    _, graph = build_reading_runner(config)
    config.llm.reading_agent_backend = "loop"
    _, loop = build_reading_runner(config)
    assert len({disabled, graph, loop}) == 3


def test_reading_agent_is_opt_in_and_changes_the_run_configuration(monkeypatch):
    monkeypatch.delenv("READING_AGENT_ENABLED", raising=False)
    monkeypatch.delenv("READING_AGENT_BACKEND", raising=False)
    defaults = LLMSettings(_env_file=None, DEEPSEEK_API_KEY="fake")
    assert not defaults.reading_agent_enabled
    assert defaults.reading_agent_backend == "langgraph"
    config = settings.model_copy(deep=True)
    config.llm.reading_agent_enabled = False
    _, disabled = build_reading_runner(config)
    config.llm.reading_agent_enabled = True
    _, enabled = build_reading_runner(config)
    assert enabled != disabled


def test_reading_memory_mode_changes_the_run_configuration():
    config = settings.model_copy(deep=True)
    config.llm.reading_memory_enabled = False
    _, disabled = build_reading_runner(config)
    config.llm.reading_memory_enabled = True
    _, enabled = build_reading_runner(config)
    assert enabled != disabled


async def test_empty_evidence_and_invalid_answer():
    table = evidence()
    model = SimpleNamespace(complete=AsyncMock(side_effect=[
        '{"status":"insufficient_evidence","paragraphs":[]}',
        output("正文伪造 [C9]"), output(ids=()),
    ]))
    policy = AsyncMock(return_value=None)
    read_summary = AsyncMock()
    _, generate = build_reading_callbacks(model, policy, memory=SimpleNamespace(read_summary=read_summary))
    assert (await generate("问题", (), replace(table, entries=()))).text == INSUFFICIENT_EVIDENCE
    model.complete.assert_not_called()
    policy.assert_not_awaited()
    read_summary.assert_not_awaited()
    assert (await generate("问题", (), table)).citation_numbers == ()
    with pytest.raises(ReadingModelInvalidOutput):
        await generate("问题", (), table)
    assert model.complete.await_count == 3


@pytest.mark.parametrize("available", [True, False])
async def test_optional_memory_uses_the_evidence_snapshot_and_preserves_grounding(available):
    base = evidence()
    version = datetime.now(timezone.utc), "job"
    snapshot = replace(base, entries=tuple(entry.model_copy(update={"index_version": version}) for entry in base.entries))
    history = ()
    read_summary = AsyncMock(return_value="先讨论过逍遥") if available else AsyncMock(side_effect=DependencyUnavailable())
    model = SimpleNamespace(complete=AsyncMock(side_effect=[output(ids=("C2",)), output()]))
    _, generate = build_reading_callbacks(
        model, AsyncMock(return_value=None), memory=SimpleNamespace(read_summary=read_summary),
    )

    draft = await generate("原文在哪？", history, snapshot)

    assert draft.citation_numbers == ("C1",)
    read_summary.assert_awaited_once_with(history, book_id="book", index_version=version)
    first, correct = model.complete.await_args_list
    assert first.args[1] == correct.args[1]
    assert json.loads(first.args[1]).get("history_summary") == ("先讨论过逍遥" if available else None)


@pytest.mark.parametrize("mismatch", ["book_id", "index_version"])
async def test_reading_scope_rejects_evidence_before_policy_and_model(mismatch):
    table = evidence()
    version = datetime.now(timezone.utc), "job"
    wrong = "other-book" if mismatch == "book_id" else (version[0], "old-job")
    entry = table.entries[0].model_copy(update={"index_version": version, mismatch: wrong})
    token = reading_scope.set(ReadingScope("reader", uuid4(), uuid4(), "book", version, "v1", None, "run"))
    model = SimpleNamespace(complete=AsyncMock())
    policy = AsyncMock()
    try:
        _, generate = build_reading_callbacks(model, policy)
        with pytest.raises(BookNotReady):
            await generate("原文在哪？", (), replace(table, entries=(entry,)))
    finally:
        reading_scope.reset(token)
    model.complete.assert_not_awaited()
    policy.assert_not_awaited()


async def test_multiturn_submission_commits_only_validated_turns(monkeypatch):
    session_id = uuid4()
    version = datetime.now(timezone.utc), "job"
    checkpoints = ReadingCheckpoints(InMemorySaver())
    retrieve = AsyncMock()
    service = ReadingService(None, None, checkpoints, storage=None, queue=None, retrieve=retrieve)
    monkeypatch.setattr(service, "_version", AsyncMock(return_value=version))
    chunk = RetrievedChunk("book", 1, 1.0, "逍遥游", (), 2, 2, 0, 3)
    result = HybridSearchResult(
        "book", version, (RankedEvidence(chunk, 1, None, 1.0),), (), "disabled", None,
    )
    retrieve.side_effect = [result, replace(result, evidence=(
        RankedEvidence(replace(chunk, ord=2, text="齐物论"), 1, None, 1.0),
    )), result]
    model = SimpleNamespace(complete=AsyncMock(side_effect=[
        output(), "庄子的原文", output(), "再查原文", output(ids=("C9",)), output(ids=()),
    ]))
    rewrite, generate = build_reading_callbacks(model, AsyncMock(return_value=None))

    async def submit(turn_id, question):
        session = ReadingSession(id=session_id, user_id="reader", book_id="book")
        return await service._run_locked(session, turn_id, question, generate, rewrite, None)

    await submit(uuid4(), "何为逍遥？")
    followup_id = uuid4()
    followup = await submit(followup_id, "原文在哪？")
    assert retrieve.call_args.args == ("reader", "book", "庄子的原文")
    assert followup.citations[0].citation.text == "齐物论"
    assert TurnResponse.from_turn(followup).answer_format == "markdown"
    assert (await checkpoints.read(session_id))[-1].answer_format == "markdown"
    assert await submit(followup_id, "原文在哪？") == followup
    assert model.complete.await_count == 3
    with pytest.raises(ReadingModelInvalidOutput):
        await submit(uuid4(), "还有吗？")
    assert len(await checkpoints.read(session_id)) == 2
    assert retrieve.await_count == 3


@pytest.mark.parametrize(("response", "error"), [
    (httpx.Response(429, headers={"Retry-After": "7"}), ReadingModelUnavailable),
    (httpx.Response(500), ReadingModelUnavailable),
    (httpx.Response(200, json={"choices": []}), ReadingModelInvalidOutput),
    (httpx.Response(200, json={"choices": [
        {"finish_reason": "length", "message": {"content": "{}"}},
    ]}), ReadingModelInvalidOutput),
])
async def test_chat_errors(response, error):
    config = LLMSettings(DEEPSEEK_BASE_URL="https://example.test/prefix/v1", DEEPSEEK_API_KEY="key")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        with pytest.raises(error) as failure:
            await DeepSeekReadingChat(client, config).complete("system", "user", stage="test",
                                                              timeout=1, max_tokens=32)
        if response.status_code == 429:
            assert isinstance(failure.value.__cause__, LLMRateLimitError)
            assert failure.value.__cause__.retry_after_seconds == 7
        elif response.is_success and response.json()["choices"]:
            assert isinstance(failure.value.__cause__, TokenLimitExceeded)


async def test_chat_prefix_timeout_and_configuration():
    config = LLMSettings(DEEPSEEK_BASE_URL="https://example.test/prefix/v1/", DEEPSEEK_API_KEY="key")

    def handle(request):
        assert request.url.path == "/prefix/v1/chat/completions"
        assert json.loads(request.content)["response_format"] == {"type": "json_object"}
        raise httpx.ReadTimeout("timeout")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        options = dict(stage="test", timeout=1, max_tokens=32, json_object=True)
        with pytest.raises(ReadingTurnTimeout) as failure:
            await DeepSeekReadingChat(client, config).complete("system", "user", **options)
        assert isinstance(failure.value.__cause__, LLMTimeoutError)
        invalid = config.model_copy(update={"api_key": ""})
        with pytest.raises(ReadingModelUnavailable):
            await DeepSeekReadingChat(client, invalid).complete("system", "user", **options)


async def test_checkpoint_access_errors_keep_operation_and_cause(monkeypatch):
    checkpoints = ReadingCheckpoints(InMemorySaver())
    outage = OSError("private connection detail")
    monkeypatch.setattr(checkpoints, "_graph", SimpleNamespace(
        aget_state=AsyncMock(side_effect=outage),
        aupdate_state=AsyncMock(side_effect=outage),
    ))
    session_id = uuid4()
    with pytest.raises(ReadingStateUnavailable) as read:
        await checkpoints.read(session_id)
    with pytest.raises(ReadingStateWriteFailed) as write:
        await checkpoints.save(session_id, ())

    for error in (read.value, write.value):
        assert isinstance(error, CheckpointError)
        assert error.__cause__ is outage
        assert "private connection detail" not in error.message


def test_reading_routes_and_feature_switch(monkeypatch):
    app = FastAPI()
    install_api(app)
    app.include_router(router)
    session_id = uuid4()
    table = evidence()
    citation = table.entries[0]
    turn = CompletedTurn(
        turn_id=uuid4(), question="问题", answer="解释 [C1]",
        citation_check=table.validate(table.id, ("C1",)), evidence_count=1,
    )
    view = ReadingTurn(turn, (resolve_citation(citation, None),))
    service = SimpleNamespace(
        create_session=AsyncMock(return_value=ReadingSession(
            id=session_id, book_id="book", created_at=datetime.now(timezone.utc),
        )),
        load_skill_config=AsyncMock(return_value=None),
        run_turn=AsyncMock(return_value=view),
        read_history=AsyncMock(return_value=(view,)),
    )
    app.state.reading_service = service
    app.state.reading_chat = object()
    client = TestClient(app, headers={"X-User-Id": "reader", "X-Request-Id": "req-test"})
    path = f"/api/v1/reading-sessions/{session_id}/turns"
    body = {"turn_id": str(turn.turn_id), "question": "问题"}
    monkeypatch.setattr(settings.retrieval, "qa_enabled", False)
    assert client.post("/api/v1/books/book/reading-sessions").status_code == 201
    assert client.post(path, json=body).json()["code"] == "READING_QA_DISABLED"
    assert client.get(path).json()["data"][0]["status"] == "answered"
    service.run_turn.assert_not_called()
    monkeypatch.setattr(settings.retrieval, "qa_enabled", True)
    assert client.post(path, json={**body, "question": " "}).status_code == 422
    response = client.post(path, json=body)
    assert response.status_code == 200
    assert response.json()["request_id"] == "req-test"
    assert response.json()["data"]["citations"][0]["location"] == "unavailable"
    assert "index_version" not in response.json()["data"]["citations"][0]
    assert TestClient(app).get(path).status_code == 401
    service.read_history.side_effect = ReadingSessionNotFound()
    assert client.get(path).status_code == 404
