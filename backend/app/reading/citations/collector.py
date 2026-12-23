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
    web_queries: tuple[str, ...] = ()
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
        self.web_queries = ()

    def project(self, request):
        index = max(i for i, m in enumerate(request.messages) if m.role == "user")
        found = False
        succeeded = False
        queries = []
        pages = {}
        for message in request.messages[index + 1 :]:
            if message.role != "tool":
                continue
            output = json.loads(message.content).get("output", {})
            if not isinstance(output, dict) or "web_results" not in output:
                continue
            rows = output["web_results"]
            if rows is not None and not isinstance(rows, list):
                continue
            found = True
            succeeded = succeeded or rows is not None
            query = output.get("query")
            if isinstance(query, str) and query and query not in queries:
                queries.append(query)
            for page in rows or []:
                if isinstance(page, dict) and page.get("url") and page.get("title"):
                    pages.setdefault(page["url"], {"title": page["title"], "url": page["url"]})
        web = {}
        if found:
            web["web"] = list(pages.values()) if pages else ([] if succeeded else None)
            if queries:
                web["web_queries"] = queries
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
        self.web_queries = ()
        for record in records:
            if (
                "rows" not in record
                or set(record) - {"rows", "web", "web_queries"}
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
                self.web_used = True
                self.web_sources = sources
            if "web_queries" in record:
                queries = record["web_queries"]
                if type(queries) is not list or any(
                    not isinstance(query, str) or not query for query in queries
                ):
                    raise InvalidCheckpoint("Invalid web queries")
                self.web_queries = tuple(queries)
            for raw in record["rows"]:
                item = Evidence.model_validate(raw)
                if seen.setdefault(item.citation_id, item) != item:
                    raise InvalidCheckpoint("Conflicting evidence")
        self.evidence = tuple(seen.values())
