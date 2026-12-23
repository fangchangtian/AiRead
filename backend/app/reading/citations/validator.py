"""Resolve against the authorized original. Never trust model-supplied coordinates."""

from app.books.indexing import passage
from app.books.reading import visible_version
from app.tasks.delivery import AnswerRejected, DeliveryRejected
from ..agent.tools import evidence
from .collector import fingerprint
from .models import Citation
from .parser import parse


def _original_excerpt(source, requested):
    """Only restore layout differences at a unique, contiguous source span."""
    if not requested or not requested.strip() or requested in source:
        return requested
    needle = "".join(requested.split())
    positions = [i for i, char in enumerate(source) if not char.isspace()]
    compact = "".join(source[i] for i in positions)
    start = compact.find(needle)
    if start < 0 or compact.find(needle, start + 1) >= 0:
        return requested
    return source[positions[start] : positions[start + len(needle) - 1] + 1]


def validate(answer, records, version, body, bound):
    if len(body) != version.length or not 0 <= bound <= len(body):
        raise DeliveryRejected()
    version = visible_version(version, body, bound)
    sources = {}
    for record in records:
        a, b = record.start, record.end
        if not (0 <= a < b <= bound and b - a <= 8192):
            raise DeliveryRejected()
        original = passage(version, body, a, b)
        if (
            record.citation_id != evidence(version, original)["citation_id"]
            or fingerprint(original.text) != record.text_digest
            or record.citation_id in sources
        ):
            raise DeliveryRejected()
        sources[record.citation_id] = original

    # Only a bad answer may release the queue. Receipt, access and storage
    # inconsistencies above must still block publication and later questions.
    try:
        return _render(answer, sources, version, body)
    except DeliveryRejected as exc:
        raise AnswerRejected() from exc


def _render(answer, sources, version, body):
    answer_parts = []
    length = 0
    cards = {}
    offsets = {}
    warnings = set()

    def append(text):
        nonlocal length
        length += len(text)
        answer_parts.append(text)

    for token in parse(answer):
        if isinstance(token, str):
            append(token)
            continue
        original = sources.get(token.source)
        excerpt = _original_excerpt(original.text, token.excerpt) if original else None
        if not token.quote and token.adjacent_quote is not None:
            if not token.adjacent_quote.strip() or original is None:
                raise DeliveryRejected()
            quoted = _original_excerpt(original.text, token.adjacent_quote)
            if quoted not in original.text:
                raise DeliveryRejected()
            if quoted != token.adjacent_quote:
                # The parser anchors this quote at the end of the preceding text.
                before, _, after = answer_parts[-1].rpartition(token.adjacent_quote)
                answer_parts[-1] = before + quoted + after
                length += len(quoted) - len(token.adjacent_quote)
            if excerpt is None:
                excerpt = quoted
            elif quoted not in excerpt:
                raise DeliveryRejected()
        if original is None:
            if token.quote:
                raise DeliveryRejected()
            warnings.add("UNVERIFIED_CITATION_REMOVED")
            continue
        a, b = original.anchor.start, original.anchor.end
        precision = "passage"
        if excerpt is not None or token.quote:
            pos = original.text.find(excerpt) if excerpt and excerpt.strip() else -1
            if pos < 0:
                if token.quote or token.adjacent_quote is not None:
                    raise DeliveryRejected()
                warnings.add("UNVERIFIED_CITATION_REMOVED")
                continue
            if original.text.find(excerpt, pos + 1) < 0:
                a += pos
                b = a + len(excerpt)
                precision = "excerpt"
            else:
                warnings.add("AMBIGUOUS_EXCERPT")
            if token.quote:
                append("“" + excerpt + "”")
        key = (a, b)
        if key not in cards:
            p = passage(version, body, a, b)
            meta = evidence(version, p)
            cards[key] = Citation(
                number=len(cards) + 1,
                anchor=p.anchor,
                text=p.text,
                page_start=p.page,
                page_end=meta["page_end"],
                heading_path=meta["heading_path"],
                precision=precision,
                offsets=[],
            )
            offsets[key] = []
        offsets[key].append(length)
        append(f"[{cards[key].number}]")
    rendered = "".join(answer_parts)
    if not rendered.strip() or "\0" in rendered:
        raise DeliveryRejected()
    return dict(
        answer=rendered,
        citations=[
            card.model_dump(mode="json") | {"offsets": offsets[key]}
            for key, card in cards.items()
        ],
        citation_warnings=sorted(warnings),
    )
