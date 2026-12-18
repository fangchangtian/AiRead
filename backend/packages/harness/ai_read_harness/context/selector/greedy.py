from dataclasses import dataclass
from typing import Protocol

from ..strategy import ContextRejectionReason as Reject
from ..strategy import MinimumSelection, OmittedCandidate, Rule, SelectionResult, group
from ..strategy import OmissionReason as Why


class ContextSelector(Protocol):
    def select(self, items, rules, ranker, budget, count) -> SelectionResult: ...


@dataclass(frozen=True, slots=True)
class GreedySelector:
    minimum: tuple[MinimumSelection, ...] = ()
    quotas: tuple[tuple[str, int], ...] = ()
    max_candidates: int | None = None

    def __post_init__(self):
        if (
            (self.max_candidates is not None and self.max_candidates < 0)
            or any(v < 0 for _, v in self.quotas)
            or len(dict(self.quotas)) != len(self.quotas)
        ):
            raise ValueError("Invalid candidate limits")

    def select(self, items, rules, ranker, budget, count):
        ranked = ranker.rank(items)
        if sorted(c.candidate_id for c in ranked) != sorted(
            c.candidate_id for c in items
        ):
            raise ValueError("Invalid ranking")
        groups = {}
        for c in sorted(ranked, key=lambda c: rules[c.candidate_id] != Rule.PREFER):
            groups.setdefault(group(c), []).append(c)
        chosen = set()
        omitted = {}

        def selected(keys):
            return tuple(c for c in items if group(c) in keys)

        def end(reason=None, trial=None):
            result = selected(chosen if trial is None else trial)
            return SelectionResult(
                result,
                tuple(
                    OmittedCandidate(
                        c.candidate_id, omitted.get(group(c), Why.OVER_BUDGET)
                    )
                    for c in items
                    if c not in result
                ),
                count(result),
                reason,
            )

        for key, cs in groups.items():
            rule = rules[cs[0].candidate_id]
            if rule == Rule.REQUIRE:
                chosen.add(key)
            if rule == Rule.OMIT:
                omitted[key] = Why.OMIT
        base = count(selected(chosen))
        if not budget.preflight(base).fits:
            return end(Reject.REQUIRED_OVER_BUDGET)
        for m in self.minimum:

            def amount(keys):
                return sum(c.kind == m.kind for c in selected(keys))

            if amount(set(groups) - set(omitted)) < m.count:
                return end(Reject.MISSING_REQUIRED_MATERIAL)
            failed = None
            for key in groups:
                if amount(chosen) >= m.count:
                    break
                trial = chosen | {key}
                if key in omitted or amount(trial) == amount(chosen):
                    continue
                if budget.preflight(count(selected(trial))).fits:
                    chosen = trial
                else:
                    failed = trial
            if amount(chosen) < m.count:
                return end(Reject.CONSTRAINT_OVER_BUDGET, failed)
        quotas = dict(self.quotas)
        spent = {}
        for soft in [True, False] if quotas else [False]:
            for key, cs in groups.items():
                if key in chosen or omitted.get(key) == Why.OMIT:
                    continue
                trial = chosen | {key}
                if (
                    self.max_candidates is not None
                    and len(selected(trial)) > self.max_candidates
                ):
                    omitted[key] = Why.LIMIT
                    continue
                cost = count(selected(trial))
                kind = cs[0].kind
                delta = cost.tokens - count(selected(chosen)).tokens
                if (
                    soft
                    and kind in quotas
                    and spent.get(kind, 0) + delta > quotas[kind]
                ):
                    omitted[key] = Why.QUOTA
                    continue
                if budget.preflight(cost).fits:
                    chosen = trial
                    spent[kind] = spent.get(kind, 0) + delta
                else:
                    omitted[key] = Why.OVER_BUDGET
        return end()
