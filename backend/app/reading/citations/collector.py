"""Collect only typed reference fields of the final JSON request."""

import json
from hashlib import sha256

from ai_read_harness.agent import AgentCompleted, PolicyIdentity
from ai_read_harness.checkpoints import InvalidCheckpoint
from .models import Evidence
from ..models import WebSource


class ReadingCompleted(AgentCompleted):
    web_used: bool = False
    web_sources: list[WebSource] | None = None
    run_id: str
    evidence: tuple[Evidence, ...]


def fingerprint(text):
    return sha256(text.encode("utf-8")).hexdigest()


def projected_rows(request):
    # ReadingRenderer puts the current task after all historical pairs.
    messages = request.messages
    index = max(i for i, m in enumerate(messages) if m.role == "user")
    for row in json.loads(messages[index].content).get("references", []):
        if "citation_id" in row:
            yield row, row["char_start"], row["char_end"]
    for message in messages[index + 1 :]:
        if message.role != "tool":
            continue
        output = json.loads(message.content).get("output", {})
        rows = [output] if "citation_id" in output else output.get("hits", [])
        for row in rows:
            yield row, row["start"], row["end"]


class ReadingReceipts:
    identity = PolicyIdentity(name="reading.evidence", version="1", configuration={})

    def __init__(self):
        self.evidence = None
        self.web_used = False
        self.web_sources = None

    def project(self, request):
        web = {}
        for message in reversed(request.messages):
            if message.role == "user":
                break
            if message.role != "tool":
                continue
            output = json.loads(message.content).get("output", {})
            if "web_results" in output:
                pages = output["web_results"]
                web["web"] = (
                    None
                    if pages is None
                    else [{"title": p["title"], "url": p["url"]} for p in pages]
                )
                break
        return {
            **web,
            "rows": [
                Evidence(
                    citation_id=row["citation_id"],
                    start=start,
                    end=end,
                    text_digest=fingerprint(row["text"]),
                ).model_dump(mode="json")
                for row, start, end in projected_rows(request)
            ],
        }

    def restore(self, records):
        seen = {}
        self.web_used = False
        self.web_sources = None
        for record in records:
            if (
                set(record) not in ({"rows"}, {"rows", "web"})
                or type(record["rows"]) is not list
            ):
                raise InvalidCheckpoint("Invalid evidence receipt")
            if "web" in record:
                pages = record["web"]
                sources = (
                    None
                    if pages is None
                    else [WebSource.model_validate(p) for p in pages]
                )
                if self.web_used and self.web_sources != sources:
                    raise InvalidCheckpoint("Conflicting web sources")
                self.web_used = True
                self.web_sources = sources
            for raw in record["rows"]:
                item = Evidence.model_validate(raw)
                if seen.setdefault(item.citation_id, item) != item:
                    raise InvalidCheckpoint("Conflicting evidence")
        self.evidence = tuple(seen.values())
