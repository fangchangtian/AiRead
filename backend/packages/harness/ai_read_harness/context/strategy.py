from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from ai_read_harness.models import InputTokenCount

from .contracts import ContextCandidate


class ContextRejectionReason(StrEnum):
    REQUIRED_OVER_BUDGET = "required_over_budget"
    CONSTRAINT_OVER_BUDGET = "constraint_over_budget"
    MISSING_REQUIRED_MATERIAL = "missing_required_material"


class OmissionReason(StrEnum):
    OVER_BUDGET = "over_budget"
    OMIT = "policy_excluded"
    DUPLICATE = "duplicate"
    LIMIT = "limit"
    QUOTA = "quota"


class Rule(StrEnum):
    REQUIRE = "require"
    OMIT = "omit"
    PREFER = "prefer"


@dataclass(frozen=True, slots=True)
class MinimumSelection:
    kind: str
    count: int

    def __post_init__(self):
        if self.count < 1:
            raise ValueError("Invalid minimum")


@dataclass(frozen=True, slots=True)
class OmittedCandidate:
    candidate_id: str
    reason: OmissionReason


@dataclass(frozen=True, slots=True)
class SelectionResult:
    selected: tuple[ContextCandidate, ...]
    omitted: tuple[OmittedCandidate, ...]
    input_count: InputTokenCount
    rejection: ContextRejectionReason | None


class CandidatePolicy(Protocol):
    name: str
    version: str

    def decide(self, candidate: ContextCandidate) -> Rule | None: ...


class CandidateRanker(Protocol):
    def rank(self, items): ...


@dataclass(frozen=True, slots=True)
class Ranker:
    priority: tuple[str, ...] = ()
    recent: tuple[str, ...] = ("history", "tool_interaction")

    def rank(self, items):
        def key(c):
            return (
                self.priority.index(c.kind)
                if c.kind in self.priority
                else len(self.priority),
                -c.order if c.kind in self.recent else c.order,
            )

        return tuple(sorted(items, key=key))


def group(c):
    return (c.group_id is not None, c.group_id or c.candidate_id)


def constraints(items, policies, aliases=None):
    aliases = aliases or {}
    latest = max(
        (c.payload.step for c in items if c.kind == "tool_interaction"), default=None
    )
    rules = {}
    for c in items:
        key = (
            group(c)
            if c.group_id is not None
            else (False, aliases.get(c.candidate_id, c.candidate_id))
        )
        values = rules.setdefault(key, set())
        if c.kind == "tool_interaction" and c.payload.step == latest:
            values.add(Rule.REQUIRE)
        for p in policies:
            rule = p.decide(c)
            if rule is not None:
                values.add(Rule(rule))
        if {Rule.REQUIRE, Rule.OMIT} <= values:
            raise ValueError("Conflicting candidate policies")
    return {
        c.candidate_id: next((r for r in Rule if r in rules[group(c)]), None)
        for c in items
        if c.candidate_id not in aliases
    }
