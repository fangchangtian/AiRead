import json

import httpx

from ai_read_harness.rag.chunking.chunker import chunk_document
from ai_read_harness.rag.chunking.options import ChunkingOptions
from ai_read_harness.rag.parsing.registry import parse_document
from ai_read_harness.rag.parsing.types import ParseInput
from evals.reading.evaluate import CASES_PATH, run, score, text_source


def load_fixture():
    return json.loads(CASES_PATH.read_bytes())


async def test_gold_quotes_and_offsets_match_real_txt_chunks():
    fixture = load_fixture()
    for role, book in fixture["books"].items():
        raw = book["text"].encode()
        document = await parse_document(ParseInput(role, f"{role}.txt", "text/plain", raw))
        source = text_source(raw)
        for strategy in ("legacy", "paragraph-v2"):
            chunks = await chunk_document(document, ChunkingOptions(strategy=strategy))
            assert all(source[chunk.char_start:chunk.char_end] == chunk.text for chunk in chunks)
            for case in fixture["turns"]:
                if case["book"] == role and case["quote"]:
                    assert any(case["quote"] in chunk.text for chunk in chunks), case["id"]


def test_evaluation_runs_upload_ingest_turns_replay_reimport_and_access_checks():
    fixture = load_fixture()
    cases = {(case["book"], case["question"]): case for case in fixture["turns"]}
    sources = {role: text_source(book["text"].encode()) for role, book in fixture["books"].items()}
    history = {role: {} for role in fixture["books"]}
    runs = {}
    jobs = {}
    uploads = iter(fixture["books"])

    def submit_run(request: httpx.Request) -> tuple[dict, int]:
        assert request.method == "POST"
        body = json.loads(request.content)
        role = body["session_id"]
        turn_id = body["turn_id"]
        assert request.headers["Idempotency-Key"] == turn_id
        if turn_id in runs:
            return runs[turn_id], 200
        case = cases[role, body["question"]]
        quote = case["quote"]
        result = {**body, "answer": "证据不足", "status": "insufficient_evidence", "citations": []}
        if quote:
            start = sources[role].index(quote)
            result.update(answer=case["answers"][0], status="answered", citations=[{
                "book_id": role, "ord": 0, "char_start": start, "char_end": start + len(quote), "location": "passage",
                "text": quote,
            }])
        history[role][turn_id] = result
        completed = {
            "run_id": turn_id, "status": "completed", "config_version": "test-config", "attempt": 1, "result": result,
        }
        runs[turn_id] = completed
        return completed, 202

    def handler(request: httpx.Request) -> httpx.Response:
        def respond(value, status=200):
            return httpx.Response(status, json={"data": value}, headers={"x-request-id": "fake-request"})

        parts = request.url.path.split("/")[3:]
        if request.headers["X-User-Id"] == "outsider":
            return respond(None, 404)
        if parts == ["runs"]:
            return respond(*submit_run(request))
        if parts == ["books"]:
            assert request.method == "POST" and "multipart/form-data" in request.headers["content-type"]
            return respond({"book": {"id": next(uploads)}}, 201)
        resource, role, *endpoint = parts
        if resource == "reading-sessions":
            assert endpoint == ["turns"] and request.method == "GET"
            return respond(list(history[role].values()))
        assert resource == "books"
        if endpoint == ["ingest"]:
            mode = json.loads(request.content)["mode"]
            jobs[role] = {"id": f"{role}-{mode}", "stage": "done", "error": None}
            if mode == "full":
                for turn_id, turn in history[role].items():
                    history[role][turn_id] = {
                        **turn, "citations": [{**citation, "location": "stale"} for citation in turn["citations"]],
                    }
            return respond({"job": jobs[role]}, 202)
        if endpoint == ["jobs", "latest"]:
            return respond({"job": jobs[role], "book_status": "ready"})
        if endpoint == ["reading-sessions"]:
            return respond({"session_id": role}, 201)
        assert endpoint == ["document"] and request.method == "GET"
        return respond({
            "book_id": role, "document_revision": jobs[role]["id"], "next_start": None,
            "chunks": [{"ord": 0, "text": sources[role]}],
        })

    transport = httpx.MockTransport(handler)
    report = {"books": {}, "checks": {}, "turns": []}
    with (
        httpx.Client(transport=transport, base_url="http://test", headers={"X-User-Id": "owner"}) as owner,
        httpx.Client(transport=transport, base_url="http://test", headers={"X-User-Id": "outsider"}) as outsider,
    ):
        run(owner, outsider, fixture, report, 1)
    assert all(report["checks"].values())
    assert len(report["turns"]) == len(fixture["turns"])
    assert all(turn["passed"] for turn in report["turns"])


def test_same_book_citation_checks_exact_offset_and_owning_book():
    case = {"quote": "银钟", "answers": ["计时器"]}
    result = {"status": "answered", "answer": "计时器", "citations": [{
        "book_id": "control", "location": "passage", "char_start": 0, "char_end": 2, "text": "银钟",
    }]}
    assert not score(case, result, "main", "银钟")["passed"]
    assert not score(case, result, "control", "红灯")["passed"]
    assert score(case, result, "control", "银钟")["passed"]
    result["citations"].append({"source": "web", "location": "web", "url": "https://example.org/", "text": "银钟"})
    mixed = score(case, result, "control", "银钟")
    assert mixed["web_citations"] == mixed["located_citations"] == 1
    assert not mixed["passed"]
