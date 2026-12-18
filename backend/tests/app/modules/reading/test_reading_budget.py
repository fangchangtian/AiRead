import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from ai_read_harness.models import InputTokenCount, ModelUsage
from app.bootstrap.reading import bind_reading_callbacks
from app.bootstrap.registry import build_reading_runner
from app.core.settings import LLMSettings, settings
from app.infra.llm.deepseek import DeepSeekReadingChat
from app.infra.retrieval.vector import RetrievedChunk
from app.modules.reading.citations import CitationCheck
from app.modules.reading.contracts import ReadingCompletion, ReadingModelInvalidOutput, ReadingTurnTimeout
from app.modules.reading.retrieval import HybridSearchResult, RankedEvidence
from app.modules.reading.state import CompletedTurn
from app.modules.reading.workflows.grounded_qa import answer_question, build_reading_callbacks


def _answer(citation_id="C1"):
    return json.dumps({"status": "answered", "paragraphs": [{"text": "解释", "citation_ids": [citation_id]}]})


def _provider_response(text, *, reason="stop", usage=None):
    return httpx.Response(200, json={
        "choices": [{"finish_reason": reason, "message": {"content": text}}], "usage": usage,
    })


def _metered_model(*responses, count=None, window=8192, output_limit=None):
    return SimpleNamespace(
        complete=AsyncMock(side_effect=AssertionError("Use the metered entry point")),
        complete_with_usage=AsyncMock(side_effect=responses),
        count_input_tokens=count or (lambda *args, **kwargs: InputTokenCount(tokens=80, precision="exact")),
        context_window_tokens=lambda: window,
        output_limit_tokens=lambda: output_limit,
    )


def _reported(text, total):
    return ReadingCompletion(text, ModelUsage(total_tokens=total))


def _stages(model):
    return [call.kwargs["stage"] for call in model.complete_with_usage.await_args_list]


@pytest.fixture
def reading_turn():
    version = datetime(2026, 12, 9, tzinfo=UTC), "index"
    chunk = RetrievedChunk("book", 1, 1.0, "逍遥游", (), 1, 1, 0, 3)
    retrieval = HybridSearchResult("book", version, (RankedEvidence(chunk, 1, None, 1.0),), (), "disabled", None)
    retrieve = AsyncMock(return_value=retrieval)
    history = (CompletedTurn(
        turn_id=uuid4(), question="何为逍遥？", answer="已有解释",
        citation_check=CitationCheck(citations=(), unknown_numbers=()), evidence_count=0,
    ),)

    async def run(callbacks, *, use_history=True):
        rewrite, generate = callbacks
        return await answer_question("原文在哪？", history if use_history else (), turn_id=uuid4(), book_id="book",
                                     expected_version=version, retrieve=retrieve, generate=generate, rewrite=rewrite)

    return run, retrieve


@pytest.mark.parametrize("turn_limit", [2377, 2378])
async def test_reading_turn_budget_charges_rewrite_and_invalid_answer_before_correction(reading_turn, turn_limit):
    run, retrieve = reading_turn
    responses = (_reported("逍遥游 原文", 100), _reported(_answer("C9"), 150), _reported(_answer(), 70))
    model = _metered_model(*(responses * 2))
    callbacks = build_reading_callbacks(model, AsyncMock(return_value=None), max_total_tokens=turn_limit)

    if turn_limit == 2377:
        with pytest.raises(ReadingModelInvalidOutput):
            await run(callbacks)
        assert _stages(model) == ["rewrite", "generate"]
    else:
        assert (await run(callbacks)).answer == "解释 [C1]"
        assert (await run(callbacks)).answer == "解释 [C1]"
        assert _stages(model) == ["rewrite", "generate", "correct"] * 2
        for first, correction in zip(model.complete_with_usage.await_args_list[1::3],
                                     model.complete_with_usage.await_args_list[2::3], strict=True):
            assert json.loads(first.args[1])["evidence"] == json.loads(correction.args[1])["evidence"]
    assert retrieve.call_args.args == ("逍遥游 原文",)


@pytest.mark.parametrize("token_selection", [True, False])
async def test_over_budget_rewrite_is_not_sent_and_generation_uses_original_query(reading_turn, token_selection):
    run, retrieve = reading_turn

    def count(*args, max_tokens, **kwargs):
        return InputTokenCount(tokens=2000 if max_tokens == 512 else 80, precision="exact")

    model = _metered_model(_reported(_answer(), 100), count=count)
    callbacks = build_reading_callbacks(
        model, AsyncMock(return_value=None), max_total_tokens=2128, token_selection=token_selection,
    )
    assert (await run(callbacks)).answer == "解释 [C1]"
    assert _stages(model) == ["generate"]
    assert retrieve.call_args.args == ("原文在哪？",)


@pytest.mark.parametrize("unknown", [ReadingCompletion("逍遥游 原文", None), ReadingTurnTimeout()])
async def test_reading_unknown_usage_blocks_later_calls_with_a_hard_budget(reading_turn, unknown):
    run, _ = reading_turn
    model = _metered_model(unknown)
    callbacks = build_reading_callbacks(model, AsyncMock(return_value=None), max_total_tokens=5600)
    with pytest.raises(ReadingModelInvalidOutput):
        await run(callbacks)
    assert _stages(model) == ["rewrite"]


async def test_reading_without_a_hard_budget_can_correct_after_missing_usage(reading_turn):
    run, _ = reading_turn
    model = _metered_model(ReadingCompletion(_answer("C9"), None), _reported(_answer(), 120))
    callbacks = build_reading_callbacks(model, AsyncMock(return_value=None))
    assert (await run(callbacks, use_history=False)).answer == "解释 [C1]"
    assert _stages(model) == ["generate", "correct"]


@pytest.mark.parametrize("usage", [None, ModelUsage(total_tokens=2200)])
async def test_reading_hard_budget_rejects_valid_answer_when_usage_cannot_be_settled(reading_turn, usage):
    run, _ = reading_turn
    model = _metered_model(ReadingCompletion(_answer(), usage))
    callbacks = build_reading_callbacks(model, AsyncMock(return_value=None), max_total_tokens=2128)
    with pytest.raises(ReadingModelInvalidOutput):
        await run(callbacks, use_history=False)
    assert _stages(model) == ["generate"]


@pytest.mark.parametrize("turn_limit", [2000, 5000])
async def test_reading_generation_checks_total_and_provider_output_limits_before_dispatch(reading_turn, turn_limit):
    run, _ = reading_turn
    model = _metered_model(output_limit=None if turn_limit == 2000 else 1024)
    callbacks = build_reading_callbacks(model, AsyncMock(return_value=None), max_total_tokens=turn_limit)
    with pytest.raises(ReadingModelInvalidOutput):
        await run(callbacks, use_history=False)
    model.complete_with_usage.assert_not_awaited()


async def test_hard_budget_requires_model_window_before_dispatch(reading_turn):
    run, _ = reading_turn
    model = _metered_model(window=None)
    callbacks = build_reading_callbacks(model, AsyncMock(return_value=None), max_total_tokens=5600)
    with pytest.raises(ReadingModelInvalidOutput):
        await run(callbacks, use_history=False)
    model.complete_with_usage.assert_not_awaited()


async def test_reading_transport_reports_usage_and_charges_truncated_output(reading_turn):
    run, _ = reading_turn
    sent = []

    def send(request):
        sent.append(request)
        return _provider_response("{}", reason="length", usage={"prompt_tokens": 800, "completion_tokens": 1900})

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        model = DeepSeekReadingChat(client, LLMSettings(DEEPSEEK_API_KEY="fake", READING_CONTEXT_WINDOW_TOKENS=8192))
        with pytest.raises(ReadingModelInvalidOutput) as error:
            await model.complete_with_usage("系统", "问题", stage="generate", max_tokens=2048, timeout=1)
        assert error.value.usage == ModelUsage(input_tokens=800, output_tokens=1900)

        # The truncated generation used 2700 tokens. Correction needs at least 2048 of the 1300 remaining.
        callbacks = build_reading_callbacks(model, AsyncMock(return_value=None), max_total_tokens=4000)
        with pytest.raises(ReadingModelInvalidOutput):
            await run(callbacks, use_history=False)
    assert len(sent) == 2
    assert json.loads(sent[1].content)["response_format"] == {"type": "json_object"}


async def test_reading_transport_returns_text_and_reported_usage():
    def send(_request):
        return _provider_response("原文", usage={"prompt_tokens": 15, "completion_tokens": 3, "total_tokens": 18})

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        model = DeepSeekReadingChat(client, LLMSettings(DEEPSEEK_API_KEY="fake"))
        options = {"stage": "rewrite", "timeout": 1, "max_tokens": 512}
        assert await model.complete_with_usage("系统", "问题", **options) == ReadingCompletion(
            "原文", ModelUsage(input_tokens=15, output_tokens=3, total_tokens=18),
        )
        assert await model.complete("系统", "问题", **options) == "原文"


def test_reading_turn_budget_changes_run_configuration_version():
    config = settings.model_copy(deep=True)
    config.llm.reading_turn_max_tokens = None
    _, default_version = build_reading_runner(config)
    config.llm.reading_turn_max_tokens = 5000
    assert build_reading_runner(config)[1] != default_version
    config.llm.reading_turn_max_tokens = None
    assert build_reading_runner(config)[1] == default_version


async def test_shared_reading_binding_applies_configured_turn_budget(reading_turn, monkeypatch):
    run, _ = reading_turn
    model = _metered_model()
    service = SimpleNamespace(load_skill_config=AsyncMock(return_value=None))
    monkeypatch.setattr(settings.llm, "reading_turn_max_tokens", 2000)
    callbacks = bind_reading_callbacks(model, service, "reader", uuid4())

    with pytest.raises(ReadingModelInvalidOutput):
        await run(callbacks, use_history=False)
    model.complete_with_usage.assert_not_awaited()
