"""Structured logs (ADR 0017).

In production every line is one JSON object:

    {"timestamp": "...", "level": "INFO", "logger": "...", "message": "...",
     "request_id": "...", "tenant_id": "...", "document_id": "...",
     "trace_id": "..."}

A log platform (CloudWatch Logs Insights, Loki, Datadog...) can then filter
on fields (`document_id = "..."`, `level = "ERROR"`) instead of parsing text
with regular expressions. Locally, LOG_FORMAT=text keeps lines readable.

The context (which request, tenant, document) is set ONCE per request or
job with `log_context(...)`, not repeated in every logger call. It lives in
a ContextVar: each thread and each asyncio task sees its own value, so two
requests handled at the same time never mix their ids.
"""

import json
import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime

from opentelemetry import trace

HANDLER_NAME = "invoice_extractor"
TEXT_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

_context: ContextVar[dict[str, str] | None] = ContextVar("log_context", default=None)

# Attributes every LogRecord has. Anything else on a record came from
# `logger.info(..., extra={...})` and is written as a field of its own.
_RECORD_ATTRIBUTES = set(vars(logging.LogRecord("", 0, "", 0, "", (), None))) | {
    "message",
    "asctime",
    "context",
}


@contextmanager
def log_context(**fields: object) -> Iterator[None]:
    """Add fields to every log line written inside the block.

    Nested blocks add to the outer fields; leaving a block restores them.
    """
    current = _context.get() or {}
    token = _context.set({**current, **_strings(fields)})
    try:
        yield
    finally:
        _context.reset(token)


def bind(**fields: object) -> None:
    """Add fields to the current context, for the rest of the request or job.

    The dict is changed IN PLACE, on purpose. FastAPI runs each sync
    dependency and the route in separate thread pool calls, each with a
    COPY of the request's context: a new value set in one copy would be
    invisible to the others. All copies share the same dict object, so a
    tenant_id bound during authentication shows in every later line of
    the request, including the access line written by the middleware.

    Outside a `log_context` block it does nothing: there is no block end to
    clear the value, so it would stick to every later line of the thread.
    """
    current = _context.get()
    if current is not None:
        current.update(_strings(fields))


def current_context() -> dict[str, str]:
    return dict(_context.get() or {})


def _strings(fields: dict[str, object]) -> dict[str, str]:
    return {key: str(value) for key, value in fields.items() if value is not None}


class ContextFilter(logging.Filter):
    """Copies the context and the current trace ids onto each record.

    Runs in the thread that logs, when it logs: the right context is still
    current there.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        context = current_context()
        span_context = trace.get_current_span().get_span_context()
        if span_context.is_valid:
            # Same ids as in Jaeger / X-Ray: from a log line to its trace.
            context["trace_id"] = format(span_context.trace_id, "032x")
            context["span_id"] = format(span_context.span_id, "016x")
        record.context = context
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            **getattr(record, "context", {}),
        }
        for key, value in vars(record).items():
            if key not in _RECORD_ATTRIBUTES and not key.startswith("_"):
                entry[key] = value  # extra={...} fields
        if record.exc_info:
            # The whole traceback in ONE field: a multi-line traceback in
            # plain text would become one log event per line.
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str, ensure_ascii=False)


class TextFormatter(logging.Formatter):
    """The classic one-line format, with the context fields at the end."""

    def __init__(self) -> None:
        super().__init__(TEXT_FORMAT)

    def formatMessage(self, record: logging.LogRecord) -> str:
        line = super().formatMessage(record)
        context = {
            key: value
            for key, value in getattr(record, "context", {}).items()
            if key != "span_id"  # too much noise for a terminal
        }
        if not context:
            return line
        return line + " [" + " ".join(f"{k}={v}" for k, v in context.items()) + "]"


class _StderrHandler(logging.StreamHandler):
    """Writes to the CURRENT sys.stderr, looked up at each line.

    A plain StreamHandler keeps the stream it was created with. Test runners
    replace sys.stderr per test: the old one is closed afterwards, and the
    handler would then fail. (The standard library's last-resort handler
    does the same.) Logs go to stderr: stdout is for command output, and
    for the MCP protocol in `invoice-extractor mcp`.
    """

    @property
    def stream(self):  # type: ignore[override]
        return sys.stderr

    @stream.setter
    def stream(self, _value) -> None:
        pass


def configure_logging(level: str = "INFO", fmt: str = "text") -> None:
    """Send every log line of the process through one handler and format.

    Safe to call again (tests import the API module many times): the
    previous handler is replaced, not duplicated.
    """
    handler = _StderrHandler()
    handler.set_name(HANDLER_NAME)
    handler.addFilter(ContextFilter())
    handler.setFormatter(JsonFormatter() if fmt == "json" else TextFormatter())

    root = logging.getLogger()
    for old in [h for h in root.handlers if h.get_name() == HANDLER_NAME]:
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(level.upper())

    logging.getLogger("pika").setLevel(logging.WARNING)  # very chatty at INFO
    # uvicorn has its own handlers and text format: route its lines through
    # ours instead, so the whole process writes one format. Its access log
    # is replaced by our middleware's line, which has the request id.
    for name in ("uvicorn", "uvicorn.error"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
    logging.getLogger("uvicorn.access").disabled = True
