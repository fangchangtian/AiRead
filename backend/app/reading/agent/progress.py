"""Evidence progress for reading tools: new citations or web sources only."""

from ai_read_harness.agent.config import PolicyIdentity
from ai_read_harness.contracts import JSONObject

BUCKET_CHARS = 400


def _range_keys(row) -> set[str]:
    start, end = row.get("start"), row.get("end")
    if type(start) is int and type(end) is int and end > start:
        return {
            f"book:{bucket}"
            for bucket in range(start // BUCKET_CHARS, (end - 1) // BUCKET_CHARS + 1)
        }
    citation = row.get("citation_id")
    return {f"book:{citation}"} if isinstance(citation, str) else set()


class ReadingProgress:
    identity = PolicyIdentity(
        name="reading.progress",
        version="1",
        configuration={"bucket_chars": BUCKET_CHARS},
    )

    def evidence_keys(
        self,
        *,
        tool: str,
        arguments: JSONObject,
        payload: JSONObject,
    ) -> frozenset[str]:
        output = payload.get("output")
        if not isinstance(output, dict) or "error" in output:
            return frozenset()
        if tool == "book__read":
            return frozenset(_range_keys(output))
        if tool == "book__search":
            hits = output.get("hits")
            if not isinstance(hits, list):
                return frozenset()
            keys: set[str] = set()
            for hit in hits:
                if isinstance(hit, dict):
                    keys.update(_range_keys(hit))
            return frozenset(keys)
        if tool == "book__structure":
            rows = output.get("chapters")
            if not isinstance(rows, list):
                return frozenset()
            return frozenset(
                f"structure:{row.get('start')}:{row.get('title')}"
                for row in rows
                if isinstance(row, dict)
            )
        if tool == "web__search":
            pages = output.get("web_results")
            if not isinstance(pages, list):
                return frozenset()
            return frozenset(
                f"web:{page.get('url') or page.get('title') or ''}"
                for page in pages
                if isinstance(page, dict)
            )
        return frozenset()
