"""Deterministic in-process lexical retrieval, no external embedding calls."""

import re
from collections import Counter
from math import sqrt


def features(text):
    chars = "".join(text.casefold().split())
    counts = Counter(chars)
    counts.update(chars[i : i + 2] for i in range(len(chars) - 1))
    return counts


def score(query, text):
    q = query.strip().casefold()
    t = text.casefold()
    if not q or not t:
        return 0.0
    exact = float(q in t)
    terms = set(re.findall(r"\w+", q))
    lexical = sum(term in t for term in terms) / max(1, len(terms))
    a, b = features(q), features(t)
    norm = sqrt(sum(x * x for x in a.values()) * sum(x * x for x in b.values()))
    return 2 * exact + lexical + sum(n * b[k] for k, n in a.items()) / max(norm, 1)
