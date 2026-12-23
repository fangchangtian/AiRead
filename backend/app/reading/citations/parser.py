"""Reserved inline syntax. Numeric text alone never grants a citation."""

import re
from dataclasses import dataclass

from app.tasks.delivery import DeliveryRejected


@dataclass(frozen=True)
class Marker:
    source: str
    excerpt: str | None
    quote: bool
    adjacent_quote: str | None


_OPEN = re.compile(r"\[\[\s*(cite|quote)\b", re.I)
_QUOTED = re.compile(r'(?:“([^“”]*)”|「([^「」]*)」|"([^"]*)")\s*[。.,，！？!?]?\s*$')
_RAW = re.compile(r"(?i)ref-[0-9a-f]{24}|\[\s*(?:cite|quote)\s*:")


def parse(answer):
    cursor = 0
    while match := _OPEN.search(answer, cursor):
        prefix = answer[cursor : match.start()]
        if _RAW.search(prefix):
            raise DeliveryRejected()
        yield prefix
        end = answer.find("]]", match.end())
        if end < 0 or _OPEN.search(answer, match.end(), end):
            raise DeliveryRejected()
        data = answer[match.end() : end].lstrip()
        if not data.startswith(":"):
            raise DeliveryRejected()
        source, separator, text = data[1:].partition("|")
        adjacent = _QUOTED.search(prefix)
        yield Marker(
            source.strip(),
            text if separator else None,
            match[1].lower() == "quote",
            next(g for g in adjacent.groups() if g is not None) if adjacent else None,
        )
        cursor = end + 2
    if _RAW.search(answer, cursor):
        raise DeliveryRejected()
    yield answer[cursor:]
