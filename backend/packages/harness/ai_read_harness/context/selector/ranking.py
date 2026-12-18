"""Deterministic history ranking by recency and lexical relevance."""

import re
import unicodedata
from collections.abc import Callable, Iterable

from ai_read_harness.context.contracts import ContextCandidate

_TERMS = re.compile(r"[\u3400-\u9fff]|[^\W_]+", re.UNICODE)


def _terms(text: str) -> frozenset[str]:
    # Separate Han characters even when adjacent to latin words.
    normalized = unicodedata.normalize("NFKC", text).casefold()
    units = _TERMS.findall(re.sub(r"([\u3400-\u9fff])", r" \1 ", normalized))
    han_pairs = re.findall(r"(?=([\u3400-\u9fff]{2}))", normalized)
    return frozenset((*units, *han_pairs))


def history_priority(
    candidates: Iterable[ContextCandidate],
    question: str,
    text: Callable[[ContextCandidate], str],
    *,
    recent: int = 3,
) -> tuple[ContextCandidate, ...]:
    newest = sorted(candidates, key=lambda item: (-item.order, item.candidate_id))
    terms = _terms(question)
    older = sorted(
        newest[recent:],
        key=lambda item: (
            -len(terms & _terms(text(item))),
            -item.order,
            item.candidate_id,
        ),
    )
    return (*newest[:recent], *older)
