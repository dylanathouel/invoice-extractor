"""The FastAPI application.

Run it locally:  uv run fastapi dev src/invoice_extractor/api/app.py
Interactive docs: http://127.0.0.1:8000/docs
"""

import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response
from opentelemetry import trace

from invoice_extractor.api.routes import router
from invoice_extractor.config import get_settings
from invoice_extractor.observability.logs import configure_logging, log_context
from invoice_extractor.observability.tracing import API_SERVICE, setup_tracing

access_logger = logging.getLogger("invoice_extractor.api.access")

REQUEST_ID_HEADER = "X-Request-ID"
# A client may send its own id. Anything else (too long, odd characters,
# an attempt to inject text into the logs) is replaced by ours.
VALID_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")


def create_app() -> FastAPI:
    """Build a new app. A factory, so each test can get a fresh app.

    Tracing needs nothing here: FastAPI creates a span per request by
    itself, with the global tracer provider (observability/tracing.py), and
    continues the caller's trace if the request has a `traceparent` header.
    """
    app = FastAPI(
        title="invoice-extractor",
        summary="Structured data extraction for Israeli invoices and receipts",
        version="0.1.0",
    )
    app.include_router(router)
    app.middleware("http")(request_context)
    return app


async def request_context(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Give each request an id, put it in every log line, log one access line.

    The id goes back in the X-Request-ID response header: a client that
    reports a problem quotes it, and one search in the logs finds every
    line of that request (ADR 0017).
    """
    request_id = request.headers.get(REQUEST_ID_HEADER, "")
    if not VALID_REQUEST_ID.fullmatch(request_id):
        request_id = uuid.uuid4().hex
    # Also on the request's span: search a trace by request id in Jaeger.
    trace.get_current_span().set_attribute("app.request.id", request_id)

    start = time.perf_counter()
    status = 500  # if call_next raises, the client gets a 500
    with log_context(request_id=request_id):
        try:
            response = await call_next(request)
            status = response.status_code
        finally:
            path = request.url.path
            # Health checks run every few seconds: not worth a line each.
            level = logging.DEBUG if path == "/health" else logging.INFO
            access_logger.log(
                level,
                "%s %s %d",
                request.method,
                path,
                status,
                extra={
                    "http_method": request.method,
                    "http_path": path,
                    "http_status": status,
                    "duration_ms": round((time.perf_counter() - start) * 1000, 1),
                },
            )
    response.headers[REQUEST_ID_HEADER] = request_id
    return response


# Process setup, once, when the server imports this module (uvicorn or
# `fastapi dev`): log format, then tracing, then the app.
_settings = get_settings()
configure_logging(_settings.log_level, _settings.log_format)
setup_tracing(API_SERVICE, _settings.otel_exporter_otlp_endpoint)
app = create_app()
