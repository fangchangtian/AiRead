"""Run the reading acceptance corpus against one isolated API deployment."""

import argparse
import hashlib
import json
import math
from pathlib import Path
from statistics import median
from time import monotonic, perf_counter, sleep
from uuid import uuid4

import httpx

from ai_read_harness.rag.parsing.txt import decode_text, text_to_blocks
from evals.reading.telemetry import attach_metrics

CASES_PATH = Path(__file__).with_name("cases.json")


class AcceptanceError(Exception):
    pass


def expect(response: httpx.Response, status: int) -> httpx.Response:
    if response.status_code != status:
        raise AcceptanceError(
            f"{response.request.method} {response.request.url.path}: expected {status}, "
            f"got {response.status_code}; request_id={response.headers.get('x-request-id')}"
        )
    return response


def data(response: httpx.Response, status: int = 200):
    return expect(response, status).json()["data"]


def ingest(client: httpx.Client, path: str, mode: str, timeout: float) -> dict:
    started = perf_counter()
    job = data(client.post(f"{path}/ingest", json={"mode": mode}), 202)["job"]
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        latest = data(client.get(f"{path}/jobs/latest"))
        current = latest["job"]
        if current["id"] == job["id"]:
            if latest["book_status"] == "ready" and current["stage"] == "done":
                return {"job_id": job["id"], "elapsed_ms": round((perf_counter() - started) * 1000, 1)}
            if latest["book_status"] == "failed" or current["error"]:
                code = (current["error"] or {}).get("code")
                raise AcceptanceError(f"Ingest {job['id']} failed at {current['stage']}: {code}")
        sleep(1)
    raise AcceptanceError(f"Ingest {job['id']} did not reach ready within {timeout:g}s")


def score(case: dict, result: dict, book_id: str, source: str) -> dict:
    citations = result["citations"]
    book_citations = [citation for citation in citations if citation.get("source") != "web"]
    quotes = gold_quotes(case)
    expected_status = "answered" if quotes else "insufficient_evidence"
    valid = sum(citation["book_id"] == book_id and bool(citation["text"]) for citation in book_citations)
    located = sum(
        citation["book_id"] == book_id and citation["location"] == "passage"
        and 0 <= citation["char_start"] < citation["char_end"] <= len(source)
        and source[citation["char_start"]:citation["char_end"]] == citation["text"]
        for citation in book_citations
    )
    status_ok = result["status"] == expected_status
    quote_found = all(any(quote in citation["text"] for citation in book_citations) for quote in quotes) if quotes else None
    answer_groups = case.get("answer_groups", [case["answers"]])
    answer_match = all(any(value in result["answer"] for value in group) for group in answer_groups) if quotes else None
    passed = status_ok and (
        bool(citations) and valid == located == len(citations) and quote_found and answer_match
        if quotes else not citations
    )
    return {
        "status": result["status"], "expected_status": expected_status, "quote_found": quote_found,
        "answer_match": answer_match, "citations": len(citations), "same_book_citations": valid,
        "located_citations": located, "web_citations": len(citations) - len(book_citations), "passed": bool(passed),
    }


def gold_quotes(case: dict) -> tuple[str, ...]:
    if "quotes" in case:
        return tuple(case["quotes"])
    return (case["quote"],) if case.get("quote") else ()


def text_source(raw: bytes) -> str:
    # TXT offsets refer to the parsed blocks joined with blank lines.
    return "\n\n".join(block.text.strip() for block in text_to_blocks(decode_text(raw)))


def read_document(client: httpx.Client, path: str, book_id: str) -> tuple[str, list[dict]]:
    start = 0
    revision = None
    chunks = []
    while True:
        page = data(client.get(f"{path}/document", params={"start": start, "limit": 100}))
        if page["book_id"] != book_id or (revision is not None and page["document_revision"] != revision):
            raise AcceptanceError(f"Document snapshot changed while reading {book_id}")
        revision = page["document_revision"]
        chunks.extend(page["chunks"])
        next_start = page["next_start"]
        if next_start is None:
            return revision, chunks
        if next_start <= start:
            raise AcceptanceError(f"Document cursor did not advance for {book_id}")
        start = next_start


def run_question(
    client: httpx.Client, body: dict, timeout: float, *, existing: bool = False, poll_seconds: float = 0.25,
) -> tuple[dict, str | None]:
    response = client.post("/api/v1/runs", json=body, headers={"Idempotency-Key": body["turn_id"]})
    run = data(response, 200 if existing else 202)
    deadline = monotonic() + timeout
    while run["status"] in {"queued", "running"} and monotonic() < deadline:
        sleep(min(poll_seconds, max(0.0, deadline - monotonic())))
        run = data(client.get(f"/api/v1/runs/{run['run_id']}"))
    if run["status"] in {"queued", "running"}:
        raise AcceptanceError(f"Run {run['run_id']} did not finish within {timeout:g}s")
    return run, response.headers.get("x-request-id")


def run(
    client: httpx.Client, outsider: httpx.Client, fixture: dict, report: dict, ingest_timeout: float,
    *, run_timeout: float = 90, poll_seconds: float = 0.25, reimport: bool = True,
    corpus: dict | None = None,
) -> None:
    books = {}
    sessions = {}
    sources = {}
    documents = {}
    for role, book in fixture["books"].items():
        raw = book["text"].encode("utf-8")
        if corpus is None:
            response = client.post(
                "/api/v1/books", data={"title": book["title"]},
                files={"file": (f"{role}.txt", raw, "text/plain")},
            )
            book_id = data(response, 201)["book"]["id"]
        else:
            book_id = corpus[role]["book_id"]
        path = f"/api/v1/books/{book_id}"
        books[role] = path
        record = {"book_id": book_id}
        if corpus is None:
            record.update(ingest(client, path, "resume", ingest_timeout))
        revision, chunks = read_document(client, path, book_id)
        if corpus is not None and revision != corpus[role]["document_revision"]:
            raise AcceptanceError(f"Reused corpus no longer matches the original index for {role}")
        record["document_revision"] = revision
        report["books"][role] = record
        documents[role] = chunks
        sources[role] = text_source(raw)
        sessions[role] = data(client.post(f"{path}/reading-sessions"), 201)["session_id"]

    main_path = books["main"]
    turn_path = f"/api/v1/reading-sessions/{sessions['main']}/turns"
    expect(outsider.post(f"{main_path}/reading-sessions"), 404)
    expect(outsider.get(turn_path), 404)
    expect(outsider.post(
        "/api/v1/runs", json={"session_id": sessions["main"], "question": "银钟是什么？", "turn_id": str(uuid4())},
        headers={"Idempotency-Key": str(uuid4())},
    ), 404)
    report["checks"]["cross_user_denied"] = True

    first_body = first_run = None
    main_cases = {case["id"] for case in fixture["turns"] if case["book"] == "main"}
    for case in fixture["turns"]:
        role = case["book"]
        book = report["books"][role]
        body = {"session_id": sessions[role], "turn_id": str(uuid4()), "question": case["question"]}
        if "anchor_quote" in case:
            matching = [chunk["ord"] for chunk in documents[role] if case["anchor_quote"] in chunk["text"]]
            if len(matching) != 1:
                raise AcceptanceError(f"Anchor for {case['id']} matched {len(matching)} indexed passages")
            body["reading_anchor"] = {
                "book_id": book["book_id"], "document_revision": book["document_revision"], "ord": matching[0],
            }
        started = perf_counter()
        completed, request_id = run_question(client, body, run_timeout, poll_seconds=poll_seconds)
        result = completed["result"]
        row = {
            "case": case["id"], "focus": case.get("focus", "baseline"), "turn_id": body["turn_id"],
            "request_id": request_id, "run_id": completed["run_id"], "run_status": completed["status"],
            "config_version": completed["config_version"], "attempt": completed["attempt"],
            "elapsed_ms": round((perf_counter() - started) * 1000, 1),
            "gold_orders": [[chunk["ord"] for chunk in documents[role] if quote in chunk["text"]]
                            for quote in gold_quotes(case)],
        }
        if completed["status"] == "completed" and result is not None:
            row.update(answer=result["answer"], cited_orders=[citation["ord"] for citation in result["citations"]
                                                             if citation.get("source") != "web"],
                       **score(case, result, book["book_id"], sources[role]))
        else:
            row.update(error_code=completed["error_code"], passed=False)
        report["turns"].append(row)
        if first_body is None:
            first_body, first_run = body, completed

    expect(outsider.get(f"/api/v1/runs/{first_run['run_id']}"), 404)
    replay, _ = run_question(client, first_body, run_timeout, existing=True, poll_seconds=poll_seconds)
    report["checks"]["idempotent_replay"] = replay == first_run
    report["checks"]["configuration_consistent"] = len({turn["config_version"] for turn in report["turns"]}) == 1
    before = data(client.get(turn_path))
    expected_ids = [turn["turn_id"] for turn in report["turns"] if turn["case"] in main_cases]
    report["checks"]["history_in_order"] = [turn["turn_id"] for turn in before] == expected_ids

    if not reimport:
        return
    report["books"]["main"]["reimport"] = ingest(client, main_path, "full", ingest_timeout)
    after = data(client.get(turn_path))
    report["checks"]["stale_citations_preserved"] = (
        [turn["turn_id"] for turn in after] == expected_ids
        and any(citation.get("source") != "web" for turn in before for citation in turn["citations"])
        and after == [
            {**turn, "citations": [citation if citation.get("source") == "web" else {**citation, "location": "stale"}
                                   for citation in turn["citations"]]}
            for turn in before
        ]
    )
    refreshed, _ = run_question(client, {**first_body, "turn_id": str(uuid4())}, run_timeout, poll_seconds=poll_seconds)
    report["checks"]["new_citations_after_reimport"] = refreshed["status"] == "completed" and score(
        fixture["turns"][0], refreshed["result"], report["books"]["main"]["book_id"], sources["main"],
    )["passed"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True, help="Isolated API endpoint with development user headers")
    parser.add_argument("--memory", choices=("off", "on"), required=True, help="Deployment's configured Memory mode")
    parser.add_argument("--agent", choices=("off", "on"), default="off", help="Deployment's configured Agent mode")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--ingest-timeout", type=float, default=180)
    parser.add_argument("--run-timeout", type=float, default=90)
    parser.add_argument("--skip-reimport", action="store_true", help="Keep the index pinned for a comparison")
    parser.add_argument("--reuse-corpus", type=Path, help="Reuse books and index revisions from a baseline report")
    parser.add_argument("--telemetry-log", type=Path, action="append", default=[], help="Worker LOG_FORMAT=json log")
    args = parser.parse_args()
    if any(not math.isfinite(value) or value <= 0 for value in (args.ingest_timeout, args.run_timeout)):
        parser.error("Timeouts must be finite and positive")
    if args.reuse_corpus and not args.skip_reimport:
        parser.error("--reuse-corpus requires --skip-reimport")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    raw = CASES_PATH.read_bytes()
    run_id = uuid4().hex
    report = {
        "memory_mode": args.memory, "agent_mode": args.agent, "corpus_sha256": hashlib.sha256(raw).hexdigest(),
        "run_id": run_id, "books": {}, "checks": {}, "turns": [],
    }
    try:
        original = json.loads(args.reuse_corpus.read_text(encoding="utf-8")) if args.reuse_corpus else None
        if original and original["corpus_sha256"] != report["corpus_sha256"]:
            raise AcceptanceError("Reused report has a different corpus fixture")
        user_id = original["evaluation_user"] if original is not None else f"eval-{run_id}"
        report["evaluation_user"] = user_id
        with (
            httpx.Client(base_url=args.base_url, headers={"X-User-Id": user_id}, timeout=60) as client,
            httpx.Client(base_url=args.base_url, headers={"X-User-Id": f"other-{run_id}"}, timeout=60) as outsider,
        ):
            run(client, outsider, json.loads(raw), report, args.ingest_timeout,
                run_timeout=args.run_timeout, reimport=not args.skip_reimport,
                corpus=original["books"] if original is not None else None)
        if args.telemetry_log:
            attach_metrics(report, args.telemetry_log)
        if original and original.get("model") and report.get("model"):
            report["checks"]["same_model_as_baseline"] = report["model"] == original["model"]
    except (AcceptanceError, httpx.HTTPError, ValueError, KeyError, OSError) as error:
        report["error"] = str(error) if isinstance(error, AcceptanceError) else type(error).__name__
    turns = report["turns"]
    answerable = [turn for turn in turns if turn.get("gold_orders")]
    report["metrics"] = {
        "gold_quote_hits": sum(turn.get("quote_found") is True for turn in answerable),
        "answerable_cases": len(answerable),
        "citations": sum(turn.get("citations", 0) for turn in turns),
        "same_book_citations": sum(turn.get("same_book_citations", 0) for turn in turns),
        "located_citations": sum(turn.get("located_citations", 0) for turn in turns),
        "web_citations": sum(turn.get("web_citations", 0) for turn in turns),
    }
    for key in ("model_calls", "retrieval_calls", "supplemental_searches", "reported_tokens"):
        measured = [turn[key] for turn in turns if turn.get(key) is not None]
        report["metrics"][key] = {"measured_turns": len(measured), "total": sum(measured) if measured else None}
    report["metrics"]["by_focus"] = {
        focus: {
            "cases": sum(turn["focus"] == focus for turn in turns),
            "passed": sum(turn["focus"] == focus and turn["passed"] for turn in turns),
        }
        for focus in sorted({turn["focus"] for turn in turns})
    }
    report["median_turn_ms"] = median(turn["elapsed_ms"] for turn in turns) if turns else None
    report["passed"] = (bool(turns) and "error" not in report and all(report["checks"].values())
                        and all(turn["passed"] for turn in turns))
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
