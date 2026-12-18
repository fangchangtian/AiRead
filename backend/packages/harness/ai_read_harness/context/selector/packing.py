"""Fit complete candidates into a request budget and report omissions."""

from collections import Counter
from collections.abc import Callable, Iterable
from typing import TypeVar

from ai_read_harness.context.compressor.strategies.truncation import (
    MAX_SECTION_CANDIDATES as MAX_SECTION_CANDIDATES,
)
from ai_read_harness.context.compressor.strategies.truncation import truncate_candidates
from ai_read_harness.context.contracts import ContextCandidate
from ai_read_harness.context.selector.reading import ReadingSelection

T = TypeVar("T")


def select_candidates(
    sections: tuple[tuple[ContextCandidate, ...], ...],
    *,
    count: Callable[[tuple[ContextCandidate, ...]], int],
    limit: int,
    required: tuple[ContextCandidate, ...] = (),
    shares: tuple[int, ...] = (),
    evidence_floor: bool = False,
) -> ReadingSelection:
    """Try whole candidates against the complete encoded request, then share unused quotas."""
    selected = list(required)
    omitted: dict[str, str] = {}
    cost = count(required)
    baseline = cost
    bounded_sections = []
    for section in sections:
        bounded, overflow = truncate_candidates(section)
        bounded_sections.append(bounded)
        omitted.update(overflow)
    sections = tuple(bounded_sections)
    if cost > limit:
        for section in sections:
            for item in section:
                omitted[item.candidate_id] = "required_context_over_budget"
        return ReadingSelection(
            required, tuple(omitted.items()), cost, False, not evidence_floor
        )

    spent = [0] * len(sections)
    quotas = [(limit - baseline) * share // 100 for share in shares]

    def add(item: ContextCandidate, section: int, quota: int | None = None) -> bool:
        nonlocal cost
        trial = count((*selected, item))
        delta = max(0, trial - cost)
        if trial > limit:
            omitted[item.candidate_id] = "over_budget"
            return False
        if quota is not None and spent[section] + delta > quota:
            omitted[item.candidate_id] = "soft_quota"
            return False
        selected.append(item)
        spent[section] += delta
        cost = trial
        omitted.pop(item.candidate_id, None)
        return True

    if evidence_floor:
        evidence, *other = sections
        for index, item in enumerate(evidence):
            if add(item, 0):
                sections = (evidence[index + 1 :], *other)
                break
        else:
            for section in other:
                for item in section:
                    omitted[item.candidate_id] = "evidence_required"
            return ReadingSelection(required, tuple(omitted.items()), cost, True, False)

    deferred = []
    for index, section in enumerate(sections):
        quota = quotas[index] if quotas else None
        for item in section:
            if (
                not add(item, index, quota)
                and omitted[item.candidate_id] == "soft_quota"
            ):
                deferred.append((index, item))
    for index, item in deferred:
        if not add(item, index):
            omitted[item.candidate_id] = "soft_quota_exhausted"
    return ReadingSelection(tuple(selected), tuple(omitted.items()), cost, True)


def selection_counts(result: ReadingSelection) -> dict[str, int]:
    return dict(Counter(reason for _, reason in result.omitted))


def select_items_that_fit(
    items: Iterable[T], *, capacity: int, size: Callable[[T], int]
) -> tuple[T, ...]:
    selected: list[T] = []
    for item in items:
        cost = size(item)
        if cost <= capacity:
            selected.append(item)
            capacity -= cost
    return tuple(selected)
