from collections.abc import Sequence

from ai_read_harness.context.contracts import ContextCandidate

MAX_SECTION_CANDIDATES = 64


def truncate_candidates(
    candidates: tuple[ContextCandidate, ...],
) -> tuple[tuple[ContextCandidate, ...], tuple[tuple[str, str], ...]]:
    return candidates[:MAX_SECTION_CANDIDATES], tuple(
        (item.candidate_id, "candidate_limit")
        for item in candidates[MAX_SECTION_CANDIDATES:]
    )


def clip_recent_dialogue(
    turns: Sequence[tuple[str, str]], *, max_chars: int
) -> list[dict[str, str]]:
    """Project the latest turns into the reading workflow's existing character limit."""
    remaining = max_chars
    recent = []
    for question, answer in reversed(turns):
        if remaining <= 0:
            break
        question = question[:remaining]
        answer = answer[: remaining - len(question)]
        recent.append({"question": question, "answer": answer})
        remaining -= len(question) + len(answer)
    return recent[::-1]
