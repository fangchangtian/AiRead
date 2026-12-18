from ai_read_harness.context.contracts import ContextCandidate
from ai_read_harness.context.selector import (
    MAX_SECTION_CANDIDATES,
    history_priority,
    select_candidates,
)


def candidate(name, order, content):
    return ContextCandidate(name, "fixture", f"source:{name}", order, content)


def test_evidence_floor_and_shared_quota_use_the_complete_request():
    large, evidence = candidate("large", 0, 91), candidate("visible", 1, 61)
    history = candidate("history", 2, 29)
    summary = candidate("summary", 3, 8)

    def count(items):
        return 30 + sum(item.payload for item in items)

    result = select_candidates(
        ((large, evidence), (history,), (summary,)),
        count=count,
        limit=120,
        shares=(60, 30, 10),
        evidence_floor=True,
    )
    assert result.selected == (evidence, summary)
    assert result.input_tokens == 99
    assert dict(result.omitted) == {
        "large": "over_budget",
        "history": "soft_quota_exhausted",
    }
    assert result.visible_sources == {
        "visible": "source:visible",
        "summary": "source:summary",
    }

    borrowed = select_candidates(
        ((evidence,), (history,), ()),
        count=count,
        limit=120,
        shares=(60, 30, 10),
        evidence_floor=True,
    )
    assert borrowed.selected == (evidence, history)
    assert borrowed.input_tokens == 120
    assert not borrowed.omitted


def test_candidates_are_bounded_and_fixed_context_stops_before_trial_encodes():
    items = tuple(candidate(str(i), i, 1) for i in range(MAX_SECTION_CANDIDATES + 1))
    calls = []

    def count(included):
        calls.append(included)
        return len(included)

    result = select_candidates((items,), count=count, limit=MAX_SECTION_CANDIDATES)
    assert len(calls) == MAX_SECTION_CANDIDATES + 1
    assert result.omitted == ((items[-1].candidate_id, "candidate_limit"),)

    calls.clear()
    result = select_candidates((items[1:],), required=items[:1], count=count, limit=0)
    assert not result.required_fits
    assert calls == [items[:1]]


def test_rewrite_prefers_recent_then_related_and_has_a_stable_tie_breaker():
    recent = candidate("recent", 8, "其他主题")
    old = candidate("old", 3, "性善论的诠释")
    tie_a = candidate("a", 4, "何为性善论")
    tie_b = candidate("b", 4, "性善论与荀子")
    unrelated = candidate("other", 7, "关于自我")
    items = (tie_b, unrelated, old, tie_a, recent)
    for source in (items, reversed(items)):
        assert history_priority(
            source, "性善论", lambda item: item.payload, recent=1
        ) == (
            recent,
            tie_a,
            tie_b,
            old,
            unrelated,
        )
