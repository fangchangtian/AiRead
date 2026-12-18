import asyncio
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import langfuse
import pytest
from ai_read_harness.rag.types import RankedEvidence, RetrievedChunk
from ai_read_harness.run.context import RunContext
from opentelemetry.sdk.trace.export import SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.bootstrap.registry import build_reading_runner
from app.core.settings import LangfuseSettings, LLMSettings, Settings
from app.infra.llm.deepseek import DeepSeekReadingChat
from app.infra.observability.langfuse import open_reading_tracing
from app.modules.reading.contracts import ReadingModelUnavailable, ReadingTurnTimeout
from app.modules.reading.retrieval import HybridSearchResult
from app.modules.reading.workflows.grounded_qa import (
    answer_question,
    build_reading_callbacks,
)


@pytest.fixture
def trace_config(monkeypatch):
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", f"pk-lf-test-{uuid4()}")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "test-telemetry-secret")
    return LangfuseSettings(_env_file=None)


def use_exporter(monkeypatch, exporter):
    client = langfuse.Langfuse
    monkeypatch.setattr(langfuse, "Langfuse", lambda **params: client(span_exporter=exporter, **params))


def metadata(span, key):
    return json.loads(span.attributes[f"langfuse.observation.metadata.{key}"])


async def test_reading_trace_records_stages_and_attempts_without_content(monkeypatch, trace_config):
    exporter = InMemorySpanExporter()
    use_exporter(monkeypatch, exporter)
    version = (datetime.now(timezone.utc), "test")
    chunk = RetrievedChunk("book", 1, 1.0, "private-source", (), 1, 1, 0, 14)
    retrieve = AsyncMock(return_value=HybridSearchResult(
        "book", version, (RankedEvidence(chunk, 1, None, 1.0),), (), "disabled", None,
    ))
    responses = iter((
        {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({
            "status": "answered", "paragraphs": [{"text": "private-answer", "citation_ids": ["C1"]}],
        })}}], "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17}},
        None,
    ))

    def respond(request):
        payload = next(responses)
        return httpx.Response(200, json=payload) if payload else httpx.Response(429, text="private-error")

    config = Settings()
    async with open_reading_tracing(trace_config) as tracing, httpx.AsyncClient(
        transport=httpx.MockTransport(respond),
    ) as http:
        runner, config_version = build_reading_runner(config, tracing=tracing)
        assert config_version == build_reading_runner(config)[1]
        chat = DeepSeekReadingChat(http, LLMSettings(DEEPSEEK_API_KEY="test-deepseek-secret"))
        rewrite, generate = build_reading_callbacks(chat, AsyncMock(return_value=None), token_selection=False)

        async def run_turn():
            return await answer_question("private-question", (), turn_id=uuid4(), book_id="book",
                                         expected_version=version, retrieve=retrieve, generate=generate, rewrite=rewrite)

        turn = await runner.run(RunContext("reading:session", "run", None, config_version, attempt=1), run_turn)
        assert turn.answer == "private-answer [C1]"
        with pytest.raises(ReadingModelUnavailable):
            await runner.run(RunContext("reading:session", "run", None, config_version, attempt=2), run_turn)

    spans = exporter.get_finished_spans()
    roots = [span for span in spans if span.name == "reading.run"]
    assert len(roots) == 2
    assert {metadata(span, "attempt") for span in roots} == {1, 2}
    assert {metadata(span, "run_id") for span in roots} == {"run"}
    assert len({span.context.trace_id for span in roots}) == 2
    assert {span.attributes["session.id"] for span in spans} == {"reading:session"}
    for span in spans:
        assert "private-" not in span.to_json()
        assert "test-deepseek-secret" not in span.to_json()
        assert "test-telemetry-secret" not in span.to_json()
        if span.name != "reading.run":
            assert any(span.parent == root.context for root in roots)

    generations = [span for span in spans if span.name == "reading.model"]
    assert len(generations) == 2
    usage = generations[0].attributes["langfuse.observation.usage_details"]
    assert json.loads(usage) == {"input": 12, "output": 5, "total": 17}
    assert metadata(generations[0], "stage") == "generate"
    assert metadata(generations[1], "error_code") == "LLM_RATE_LIMITED"
    assert metadata(roots[1], "error_code") == "LLM_RATE_LIMITED"
    assert [metadata(span, "candidate_count") for span in spans if span.name == "reading.retrieval"] == [1, 1]
    assert [metadata(span, "citation_count") for span in spans if span.name == "reading.citations"] == [1]


async def test_reading_trace_classifies_timeout_and_cancel_without_exporting_exceptions(monkeypatch, trace_config):
    exporter = InMemorySpanExporter()
    use_exporter(monkeypatch, exporter)
    async with open_reading_tracing(trace_config) as tracing:
        runner, version = build_reading_runner(Settings(), tracing=tracing)

        async def timeout():
            raise ReadingTurnTimeout("private-timeout")

        async def cancel():
            raise asyncio.CancelledError("private-cancel")

        with pytest.raises(ReadingTurnTimeout):
            await runner.run(RunContext("reading:session", "timeout", None, version), timeout)
        with pytest.raises(asyncio.CancelledError):
            await runner.run(RunContext("reading:session", "cancel", None, version), cancel)

    spans = exporter.get_finished_spans()
    assert {metadata(span, "outcome") for span in spans} == {"timeout", "cancelled"}
    assert all(not span.events and "private-" not in span.to_json() for span in spans)


async def test_reading_trace_export_failure_and_disabled_mode_preserve_results(monkeypatch, trace_config):
    class UnavailableExporter(InMemorySpanExporter):
        def export(self, spans):
            super().export(spans)
            return SpanExportResult.FAILURE

    exporter = UnavailableExporter()
    use_exporter(monkeypatch, exporter)
    operation = AsyncMock(return_value="answer")
    async with open_reading_tracing(trace_config) as tracing:
        runner, version = build_reading_runner(Settings(), tracing=tracing)
        assert await runner.run(RunContext("reading:session", "run", None, version), operation) == "answer"
    assert len(exporter.get_finished_spans()) == 1

    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "false")
    async with open_reading_tracing(LangfuseSettings(_env_file=None)) as tracing:
        assert tracing is None
        runner, version = build_reading_runner(Settings(), tracing=tracing)
        assert await runner.run(RunContext("reading:session", "run", None, version), operation) == "answer"
    assert len(exporter.get_finished_spans()) == 1
