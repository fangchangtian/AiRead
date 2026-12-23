"""Never pass internal identifiers or historical citation credentials to a model."""

import json
from .models import Invalid


def project(content, question):
    source = content.get("source", {})
    payload = {
        k: content[k]
        for k in ("kind", "title", "body", "comment", "tags")
        if content[k]
    }
    payload.update(
        {k: source[k] for k in ("question", "answer", "text") if k in source}
    )
    if question.get("reading_scope") == "UP_TO_POSITION":
        bound = question["position"]["start"]
        version = question["version_id"]
        if content["kind"] == "excerpt":
            a = source["anchor"]
            safe = a["version_id"] == version and a["end"] <= bound
        else:
            safe = (
                source.get("reading_scope") == "UP_TO_POSITION"
                and source["version_id"] == version
                and source["position"]["start"] <= bound
            )
        if not safe or any(content[k] for k in ("title", "comment", "tags", "body")):
            raise Invalid("防剧透模式仅接受范围内且无自定义内容的原文或受限问答")
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)
