from ai_read_harness.models import ModelMessage

from .contracts import ContextCandidate, ToolInteraction
from .inputs import ContextReference, InitialContext


def initial_candidates(call):
    ctx = call.initial_context
    for i, m in enumerate(ctx.history):
        yield ContextCandidate(f"history:{i}", "history", f"history:{i}", i, m)
    if ctx.history_summary:
        yield ContextCandidate(
            "summary:0", "summary", "summary:0", 0, ctx.history_summary
        )
    for i, r in enumerate(ctx.references):
        yield ContextCandidate(
            f"reference:{i}", "reference", r.source_id, i, r, version=r.version
        )
    last = 0
    for t in call.interactions:
        if not last < t.step < call.step:
            raise ValueError("Invalid interaction sequence")
        last = t.step
        yield ContextCandidate(
            f"turn:{t.step}", "tool_interaction", t.decision_id, t.step, t
        )


def normalize(items):
    ids = set()
    seen = {}
    aliases = {}
    out = []
    for c in items:
        if (
            not c.candidate_id.strip()
            or not c.source_id.strip()
            or c.candidate_id in ids
            or c.order < 0
        ):
            raise ValueError("Invalid candidate identity")
        ids.add(c.candidate_id)
        p = c.payload
        if c.kind == "history":
            if not isinstance(p, ModelMessage):
                raise ValueError("Invalid history")
            InitialContext(history=(p,))
        elif c.kind == "summary":
            if not isinstance(p, str):
                raise ValueError("Invalid summary")
            InitialContext(history_summary=p)
        elif c.kind == "reference":
            if not isinstance(p, ContextReference) or (c.source_id, c.version) != (
                p.source_id,
                p.version,
            ):
                raise ValueError("Invalid reference")
            key = (p.model_dump_json(exclude={"citation_id"}), c.group_id)
            if key in seen:
                aliases[c.candidate_id] = seen[key]
                continue
            seen[key] = c.candidate_id
        elif c.kind == "tool_interaction":
            if (
                not isinstance(p, ToolInteraction)
                or not p.messages
                or not p.call_ids
                or len(p.messages) != len(p.call_ids) + 1
                or len(set(p.call_ids)) != len(p.call_ids)
                or tuple(x.provider_call_id for x in p.messages[0].tool_calls)
                != tuple(m.tool_call_id for m in p.messages[1:])
            ):
                raise ValueError("Invalid interaction")
        else:
            raise ValueError("Unknown candidate kind")
        out.append(c)
    return tuple(out), aliases
