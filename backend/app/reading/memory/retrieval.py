from app.shared.local_search import score


def eligible(q, t):
    return q.readable_end is None or (
        t.version_id == q.version_id
        and t.readable_end is not None
        and t.readable_end <= q.readable_end
    )


def recall(q, history):
    visible = [t for t in history if eligible(q, t)]
    earlier = visible[:-8]
    ranked = sorted(
        (
            (score(q.question, t.question + "\n" + t.answer), i)
            for i, t in enumerate(earlier)
        ),
        reverse=True,
    )
    return visible[-8:], [earlier[i] for s, i in ranked[:4] if s > 0]
