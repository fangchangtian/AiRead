"""Keep business dialogue atomic and render verified source coordinates."""

from dataclasses import dataclass, replace
import json
from ai_read_harness.context.pipeline import ContextPipeline, ContextPipelineSpec
from ai_read_harness.context.construction import JsonRenderer
from ai_read_harness.context.selector.greedy import GreedySelector
from ai_read_harness.context.compressor.core import CompressionSpec
from ai_read_harness.context.strategy import Rule, ContextRejectionReason

# Keep optional history compact. Required tool exchanges can use the full budget.
INPUT_TARGET = 16_000


class ReadingRenderer:
    name = "reading.json"
    version = "2"

    def render(self, data):
        request = JsonRenderer().render(data)
        messages = list(request.messages)
        i = 1 + len(data.projection.history)
        body = json.loads(messages[i].content)
        for entry, ref in zip(
            body.get("references", []), data.projection.references, strict=True
        ):
            meta = ref.citation_metadata
            if meta:
                entry.update(
                    meta.model_dump(mode="json", exclude_none=True, exclude={"url"})
                )
        messages[i] = messages[i].model_copy(
            update={
                "content": json.dumps(
                    body, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                )
            }
        )
        return request.model_copy(update={"messages": tuple(messages)})


class ReadingSelector:
    name = "reading.pairs"
    version = "3"

    def select(self, items, rules, ranker, budget, count):
        original = {c.candidate_id: c for c in items}
        paired = tuple(
            replace(c, group_id=f"pair:{c.order // 2}") if c.kind == "history" else c
            for c in items
        )
        notes = tuple(
            c
            for c in paired
            if c.kind == "reference" and c.source_id.startswith("note:")
        )
        for c in paired:
            if c.kind == "reference" and c.source_id.startswith("web:"):
                rules[c.candidate_id] = Rule.REQUIRE
        for c in notes:
            rules[c.candidate_id] = Rule.REQUIRE
        memories = ()
        overflow = set()
        for c in paired:
            if c.kind == "reference" and c.source_id.startswith("memory:"):
                if count((*memories, c)).tokens - count(()).tokens > 3000:
                    overflow.add(c.candidate_id)
                else:
                    memories = (*memories, c)
        if overflow:
            ranker = _DeferredRanker(ranker, overflow)
        # Cap the projected request without changing the Runner's trusted budget.
        limited = replace(
            budget,
            context_window=min(
                budget.context_window, INPUT_TARGET + budget.max_output_tokens
            ),
        )
        result = GreedySelector().select(paired, rules, ranker, limited, count)
        # A required exchange may exceed the soft target. Respect the real budget.
        if result.rejection and budget.preflight(result.input_count).fits:
            result = GreedySelector(max_candidates=len(result.selected)).select(
                paired, rules, ranker, budget, count
            )
        if notes and count(notes).tokens - count(()).tokens > 6000:
            result = replace(
                result, rejection=ContextRejectionReason.MISSING_REQUIRED_MATERIAL
            )
        return replace(
            result, selected=tuple(original[c.candidate_id] for c in result.selected)
        )


@dataclass
class _DeferredRanker:
    """Spend spare input capacity on lower-priority recall after the soft quota."""

    original: object
    overflow: set[str]

    def rank(self, items):
        return tuple(
            sorted(
                self.original.rank(items), key=lambda c: c.candidate_id in self.overflow
            )
        )


class ReadingRanker:
    name = "reading.recent"
    version = "2"

    def rank(self, items):
        recent = max((c.order for c in items if c.kind == "history"), default=-1)

        def priority(c):
            if c.kind == "reference":
                return (
                    0
                    if c.source_id.startswith(("selection:", "note:"))
                    else 3
                    if c.source_id.startswith("memory:")
                    else 5,
                    c.order,
                )
            if c.kind == "history":
                return (2 if recent - c.order < 4 else 4, -c.order)
            return (1, -c.order)

        return tuple(sorted(items, key=priority))


def reading_pipeline():
    return ContextPipeline(
        spec=ContextPipelineSpec(
            strategy_name="reading",
            selector=ReadingSelector(),
            ranker=ReadingRanker(),
            renderer=ReadingRenderer(),
            compression=CompressionSpec(max_rounds=0),
        )
    )
