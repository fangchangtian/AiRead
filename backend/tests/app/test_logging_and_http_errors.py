import asyncio
import json
import logging

import httpx
import pytest
import structlog
from fastapi import FastAPI
from structlog.testing import capture_logs

from app.shared.exceptions import Unauthorized
from app.shared.http import install_api
from app.shared.logging import configure_logging


def test_shared_json_logging_and_redaction(monkeypatch, capsys):
    monkeypatch.setattr(logging.root, "handlers", [])
    monkeypatch.setattr(logging.root, "level", logging.root.level)
    for name in (
        "uvicorn",
        "uvicorn.error",
        "uvicorn.access",
        "sqlalchemy.engine",
        "httpx",
        "httpcore",
    ):
        logger = logging.getLogger(name)
        monkeypatch.setattr(logger, "handlers", [])
        for attribute in ("level", "propagate", "disabled"):
            monkeypatch.setattr(logger, attribute, getattr(logger, attribute))
    previous = structlog.get_config()
    try:
        configure_logging("INFO", "json", service_role="worker")
        configure_logging("INFO", "json", service_role="worker")

        with structlog.contextvars.bound_contextvars(request_id="request-1"):
            structlog.get_logger("business").info(
                "job_ready",
                context={"authorization": "raw-secret", "question": "raw-question"},
                url="https://s3.test/book?X-Amz-Signature=raw-signature",
                note='adapter responsePayload: {"arbitrary_field": "raw-response"}\nraw-response-tail',
            )
            try:
                raise RuntimeError("raw-exception-content")
            except RuntimeError:
                logging.getLogger("uvicorn.error").exception(
                    "failure api_key=raw-api-key question=%s",
                    "raw-question with raw-question-tail",
                )
            logging.getLogger("dependency").warning(
                "decode failed: book_text: %s", "raw-book\nraw-book-tail"
            )
            logging.getLogger("dependency").warning(
                "postgresql://demo:raw-password@db.test/db"
            )
        logging.getLogger("business").debug("below-level")
        logging.getLogger("uvicorn.access").info("redundant access log")
    finally:
        for handler in logging.root.handlers:
            handler.close()
        structlog.configure(**previous)

    output = capsys.readouterr().out
    assert "raw-" not in output
    business, server, book, database = [
        json.loads(line) for line in output.splitlines()
    ]
    assert business["event"] == "job_ready"
    assert server["event"] == "standard_log"
    assert server["message"] == "failure api_key=[REDACTED] question=[REDACTED]"
    assert book["message"] == "decode failed: book_text: [REDACTED]"
    assert database["message"] == "[REDACTED_URL]"
    assert server["exception"][0]["type"] == "RuntimeError"
    for record in (business, server):
        assert record["service_role"] == "worker"
        assert record["request_id"] == "request-1"
        assert record["timestamp"].endswith("Z")
        assert {"level", "logger"} <= record.keys()


@pytest.mark.asyncio
async def test_gateway_error_contract_and_request_log():
    app = FastAPI(debug=True)
    install_api(app)

    @app.get("/books/{book_id}")
    async def book(book_id: str):
        if book_id == "failure":
            raise RuntimeError("raw-exception-content")
        if book_id == "private":
            raise Unauthorized()
        return {"ok": True}

    @app.get("/count")
    async def count(limit: int):
        return {"limit": limit}

    cases = (
        ("GET", "/books/book-1?private=raw-query", 200, None),
        ("GET", "/books/private", 401, "UNAUTHORIZED"),
        ("GET", "/count?limit=raw-value", 422, "INVALID_ARGUMENT"),
        ("GET", "/absent", 404, "NOT_FOUND"),
        ("POST", "/books/book-1", 405, "METHOD_NOT_ALLOWED"),
        ("GET", "/books/failure", 500, "INTERNAL_ERROR"),
    )
    with capture_logs(processors=[structlog.contextvars.merge_contextvars]) as logs:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            responses = await asyncio.gather(
                *(
                    client.request(method, path, headers={"X-Request-Id": f"req-{i}"})
                    for i, (method, path, _, _) in enumerate(cases)
                )
            )
            replaced = await client.get(
                "/books/book-1", headers={"X-Request-Id": "x" * 129}
            )

    access = {
        event["request_id"]: event
        for event in logs
        if event["event"] == "http_request_completed"
    }
    assert len(access) == len(cases) + 1
    for i, (response, (method, _, status, code)) in enumerate(
        zip(responses, cases, strict=True)
    ):
        request_id = f"req-{i}"
        assert response.status_code == status
        assert response.headers["X-Request-Id"] == request_id
        assert access[request_id]["method"] == method
        assert access[request_id]["status_code"] == status
        if code:
            body = response.json()
            assert body["request_id"] == request_id
            assert body["data"] is None
            assert body["code"] == code
            assert "raw-" not in response.text
    assert responses[4].headers["Allow"] == "GET"
    assert replaced.headers["X-Request-Id"].startswith("req_")
    assert access["req-0"]["route"] == "/books/{book_id}"
    assert access["req-3"]["route"] == "<unmatched>"
    assert [
        event["request_id"] for event in logs if event["event"] == "http_request_failed"
    ] == ["req-5"]


@pytest.mark.asyncio
async def test_started_response_is_not_replaced():
    from app.shared.request_context import RequestContextMiddleware

    async def stream(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        raise RuntimeError

    async def receive():
        raise AssertionError("response should not need a receive call")

    sent = []

    async def send(message):
        sent.append(message)

    with capture_logs() as logs, pytest.raises(RuntimeError):
        await RequestContextMiddleware(stream)(
            {"type": "http", "method": "GET", "headers": []}, receive, send
        )

    assert [message["type"] for message in sent] == ["http.response.start"]
    assert logs[-1]["event"] == "http_request_completed"
    assert logs[-1]["outcome"] == "stream_failed"
    assert logs[-1]["status_code"] == 200
