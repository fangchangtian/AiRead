import json

from ai_read_harness.context.compressor import ExtractiveSummary
from ai_read_harness.context.compressor.strategies.extractive import extract_summary
from ai_read_harness.context.compressor.strategies.structured import (
    project_tool_candidate,
)
from ai_read_harness.context.contracts import ContextCandidate, ToolInteraction
from ai_read_harness.models import ModelMessage, ModelToolCall


def test_summary_preserves_exact_source_spans_and_order_with_bounded_duplicates():
    turns = (
        ("old", "齐物论是什么？"),
        ("constraint", "只引用当前书的原文。"),
        ("repeat", "齐物论是什么?"),
        ("pending", "物化与齐物的关系尚待确认。"),
        ("long", "逍遥" * 150),
        ("unsafe-citation", "旧引用是 [C9]。"),
    )
    summary = extract_summary(turns)
    assert summary is not None and summary == extract_summary(turns)
    assert summary == ExtractiveSummary.model_validate_json(summary.model_dump_json())
    assert (summary.covered_turn_count, summary.covered_through_turn_id) == (
        6,
        "unsafe-citation",
    )
    assert {excerpt.kind for excerpt in summary.excerpts} == {
        "topic",
        "constraint",
        "open_question",
    }
    assert {excerpt.turn_id for excerpt in summary.excerpts} == {
        "constraint",
        "repeat",
        "pending",
        "long",
    }
    assert all(
        excerpt.text in dict(turns)[excerpt.turn_id] and len(excerpt.text) <= 80
        for excerpt in summary.excerpts
    )
    assert extract_summary((("blank", "。！？"),)) is None


def test_tool_projection_keeps_group_and_leaves_errors_and_unknown_shapes_intact():
    calls = tuple(
        ModelToolCall(provider_call_id=str(i), name="lookup", arguments={})
        for i in range(3)
    )
    assistant = ModelMessage(role="assistant", tool_calls=calls)
    outcomes = (
        json.dumps(
            {"output": {"label": "齐物", "large": "原" * 300}}, ensure_ascii=False
        ),
        json.dumps({"error_code": "TOOL_FAILED"}),
        json.dumps({"output": ["unsupported"]}),
    )
    messages = (
        assistant,
        *(
            ModelMessage(role="tool", content=outcome, tool_call_id=str(i))
            for i, outcome in enumerate(outcomes)
        ),
    )
    candidate = ContextCandidate(
        "group",
        "tool_group",
        "run",
        0,
        ToolInteraction(1, "d", messages, ("a", "b", "c")),
    )
    updated = project_tool_candidate(candidate, {"lookup": ("label",)})
    assert (
        updated.payload.messages[0] == assistant
        and updated.payload.messages[2:] == messages[2:]
    )
    assert updated.payload.messages[1].tool_call_id == "0"
    assert json.loads(updated.payload.messages[1].content) == {
        "output": {"label": "齐物"},
        "projection": {"source": "lookup", "status": "succeeded"},
    }
    assert updated.payload.call_ids == candidate.payload.call_ids
    assert candidate.payload.messages[1].content == outcomes[0]
    assert project_tool_candidate(candidate, {"lookup": ("missing",)}) == candidate
    supplied = ContextCandidate(
        "group", "tool_group", "run", 0, ToolInteraction(1, "d", messages, ())
    )
    assert project_tool_candidate(supplied, {"lookup": ("label",)}) == supplied
