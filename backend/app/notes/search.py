from typing import Literal
from app.shared.local_search import score

FieldName = Literal[
    "all",
    "title",
    "question",
    "answer",
    "excerpt",
    "comment",
    "body",
    "tags",
    "citation",
]


def fields(content):
    source = content.get("source", {})
    return dict(
        title=content["title"],
        comment=content["comment"],
        body=content["body"],
        tags=" ".join(content["tags"]),
        question=source.get("question", ""),
        answer=source.get("answer", ""),
        excerpt=source.get("text", ""),
        citation="\n".join(c["text"] for c in source.get("citations", [])),
    )


def search(rows, query, field, kind, tag):
    hits = []
    for row in rows:
        note = row["content"]
        if kind and kind != note["kind"] or tag and tag not in note["tags"]:
            continue
        matches = {}
        if query.strip():
            matches = {
                key: s
                for key, value in fields(note).items()
                if field in ("all", key) and (s := score(query, value)) > 0
            }
            if not matches:
                continue
        hits.append(
            (max(matches.values(), default=0), dict(row, matched_fields=list(matches)))
        )
    return [row for _, row in sorted(hits, key=lambda item: -item[0])]
