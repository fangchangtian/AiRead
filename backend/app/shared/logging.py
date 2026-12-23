from __future__ import annotations

import logging
import math
import re
import sys
import traceback
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import structlog

_PRIVATE_FIELDS = {
    "authorization",
    "apikey",
    "password",
    "passwd",
    "secret",
    "token",
    "credential",
    "credentials",
    "cookie",
    "setcookie",
    "dsn",
    "connectionstring",
    "signedurl",
    "presignedurl",
    "signature",
    "question",
    "query",
    "querystring",
    "questiontext",
    "originaltext",
    "text",
    "prompt",
    "document",
    "content",
    "answer",
    "documents",
    "body",
    "payload",
    "messages",
    "parameters",
    "sqlparameters",
    "requestbody",
    "responsebody",
    "request",
    "response",
    "input",
    "output",
    "booktext",
    "sourcecontent",
    "upstreampayload",
    "requestpayload",
    "responsepayload",
}
_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s<>\"']+", re.IGNORECASE)
_AUTH = re.compile(r"\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_NAMED_SECRET = re.compile(
    r"""(?ix) (\b(?:api[-_\s]?key|[a-z0-9_-]*token|password|passwd|secret|"""
    r"""authorization|cookie|credential|signature|dsn)\b["']?\s*[:=]\s*)"""
    r"""(?:"[^"]*"|'[^']*'|[^\s,&;}\]]+)"""
)
# Free-text payloads can contain unquoted words, escaped strings and multiline
# JSON. The suffix is discarded because its boundary is unknown.
_FREE_TEXT_PAYLOAD = re.compile(
    r"""(?is)(\b(?:question(?:[-_ ]?text)?|query(?:[-_ ]?string)?|prompt|answer|"""
    r"""(?:book|source|original)[-_ ]?(?:text|content)|document(?:s|[-_ ]?text)?|"""
    r"""(?:upstream|request|response)[-_ ]?(?:payload|body|content)|"""
    r"""(?:sql[-_ ]?)?parameters|payload|body|content|messages|input|output|"""
    r"""connection[-_ ]?string|(?:pre[-_ ]?)?signed[-_ ]?url)"""
    r"""\b["']?\s*[:=]\s*).*\Z"""
)


def _redact_url(match: re.Match[str]) -> str:
    url = match.group()
    try:
        parsed = urlsplit(url)
    except ValueError:
        return "[REDACTED_URL]"
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        return "[REDACTED_URL]"
    return url


def _redact(value: Any) -> Any:
    if isinstance(value, str):
        value = _FREE_TEXT_PAYLOAD.sub(r"\1[REDACTED]", value)
        value = _URL.sub(_redact_url, value)
        value = _AUTH.sub("[REDACTED]", value)
        return _NAMED_SECRET.sub(r"\1[REDACTED]", value)
    if isinstance(value, dict):
        return {
            key: "[REDACTED]"
            if re.sub(r"[^a-z0-9]", "", str(key).lower()) in _PRIVATE_FIELDS
            else _redact(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return type(value).__name__


def _exception_fields(
    logger: Any, method: str, event: dict[str, Any]
) -> dict[str, Any]:
    exc_info = event.pop("exc_info", None)
    if exc_info is True:
        exc_info = sys.exc_info()
    if isinstance(exc_info, BaseException):
        exc_info = (type(exc_info), exc_info, exc_info.__traceback__)
    if isinstance(exc_info, tuple) and exc_info[0] is not None:
        error = exc_info[1]
        chain = []
        seen = set()
        while error is not None and id(error) not in seen:
            seen.add(id(error))
            chain.append(
                {
                    "type": type(error).__name__,
                    "frames": [
                        dict(
                            file=Path(frame.filename).name,
                            line=frame.lineno,
                            function=frame.name,
                        )
                        for frame in traceback.extract_tb(error.__traceback__)
                    ],
                }
            )
            error = error.__cause__ or (
                None if error.__suppress_context__ else error.__context__
            )
        event["exception"] = chain
    return event


def _safe_fields(logger: Any, method: str, event: dict[str, Any]) -> dict[str, Any]:
    return _redact(event)


def _standard_event(logger: Any, method: str, event: dict[str, Any]) -> dict[str, Any]:
    event["message"] = event["event"]
    event["event"] = "standard_log"
    return event


def configure_logging(
    level: str = "INFO",
    log_format: Literal["console", "json"] = "console",
    *,
    service_role: str = "api",
    sql_echo: bool = False,
) -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    def add_role(logger: Any, method: str, event: dict[str, Any]) -> dict[str, Any]:
        event["service_role"] = service_role
        return event

    common = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        add_role,
    ]
    renderer = (
        structlog.processors.JSONRenderer(ensure_ascii=False, allow_nan=False)
        if log_format == "json"
        else structlog.dev.ConsoleRenderer(colors=bool(sys.stdout.isatty()))
    )
    log_level = logging.getLevelNamesMapping().get(level.strip().upper(), logging.INFO)
    handler = logging.StreamHandler(sys.stdout)
    handler.setLevel(log_level)
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=[*common, _standard_event],
            processors=[
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                _exception_fields,
                _safe_fields,
                renderer,
            ],
        )
    )
    logging.basicConfig(
        level=log_level,
        handlers=[handler],
        force=True,
    )
    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            *common,
            structlog.stdlib.PositionalArgumentsFormatter(),
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        logger_factory=structlog.stdlib.LoggerFactory(),
    )
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "sqlalchemy.engine"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True
    logging.getLogger("uvicorn.access").disabled = True
    for name in ("sqlalchemy.engine", "httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    if sql_echo:
        logging.getLogger("sqlalchemy.engine").setLevel(logging.INFO)


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)
