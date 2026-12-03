"""Distributed traces with OpenTelemetry (ADR 0018).

A trace is the story of one document across processes:

    POST /documents (API)                         <- FastAPI, built in
      ├─ INSERT                                    <- ours (trace_sql below)
      └─ publish documents.extract                 <- ours (messaging/publisher.py)
           └─ process documents.extract (worker)   <- ours, linked by the
                ├─ UPDATE ... RETURNING               traceparent header
                ├─ extract_document                <- ours (processing.py)
                │    └─ anthropic.messages.create  <- the Anthropic SDK
                └─ invoke_agent review             <- ours (review/agent.py)
                     ├─ anthropic.messages.create
                     ├─ execute_tool check_amounts
                     └─ ...

Each box is a span: a name, a start, a duration, attributes and a parent.
Spans are sent with OTLP, the standard protocol, to any backend: Jaeger
locally (docker compose), AWS X-Ray / CloudWatch in phase 7. The code does
not change with the backend, only OTEL_EXPORTER_OTLP_ENDPOINT does.

Off by default: with no endpoint, no provider is installed and every span
call of the OpenTelemetry API is a cheap no-op.
"""

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Span, SpanKind, Status, StatusCode
from sqlalchemy import Engine, event

API_SERVICE = "invoice-extractor-api"
WORKER_SERVICE = "invoice-extractor-worker"

tracer = trace.get_tracer(__name__)


def create_tracer_provider(service_name: str, endpoint: str) -> TracerProvider:
    """A provider that exports spans in batches to an OTLP/HTTP endpoint.

    service.name tells the backend which process a span comes from (API or
    worker). BatchSpanProcessor exports from a background thread, every few
    seconds: a request never waits for the tracing backend, and a backend
    that is down only loses spans, never requests.
    """
    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    exporter = OTLPSpanExporter(endpoint=f"{endpoint.rstrip('/')}/v1/traces")
    provider.add_span_processor(BatchSpanProcessor(exporter))
    return provider


def setup_tracing(service_name: str, endpoint: str | None) -> bool:
    """Install the global tracer provider if an endpoint is set. True if on.

    Call it once, at process start. Everything else uses the global
    provider: FastAPI, our spans, and the Anthropic SDK, which creates a
    span for each API call (prompts and answers are NOT recorded by
    default: invoices hold personal data).
    """
    if not endpoint:
        return False
    trace.set_tracer_provider(create_tracer_provider(service_name, endpoint))
    return True


def trace_sql(engine: Engine) -> None:
    """A span per SQL statement, as a child of the current span.

    OpenTelemetry's SQLAlchemy instrumentation does not support SQLAlchemy
    2.1 yet (it refuses to run), so we listen to SQLAlchemy's public engine
    events ourselves: the same thing the instrumentation does inside.
    Only the statement is recorded, never the parameters: they hold tenant
    data and API key hashes.
    """
    event.listen(engine, "before_cursor_execute", _sql_start)
    event.listen(engine, "after_cursor_execute", _sql_end)
    event.listen(engine, "handle_error", _sql_error)


def _sql_start(connection, _cursor, statement, _parameters, context, _many) -> None:
    keyword = statement.split(maxsplit=1)[0].upper() if statement else "SQL"
    # The execution context lives exactly as long as the statement: a safe
    # place to keep the span until the "after" or "error" event.
    context._otel_span = tracer.start_span(
        keyword,  # SELECT, INSERT, UPDATE...
        kind=SpanKind.CLIENT,
        attributes={
            "db.system.name": "postgresql",
            "db.namespace": connection.engine.url.database or "",
            "db.query.text": statement,
        },
    )


def _sql_end(_connection, _cursor, _statement, _parameters, context, _many) -> None:
    span = getattr(context, "_otel_span", None)
    if span is not None:
        span.end()


def _sql_error(exception_context) -> None:
    span = getattr(exception_context.execution_context, "_otel_span", None)
    if span is not None:
        record_error(span, exception_context.original_exception)
        span.end()


def record_error(span: Span, error: BaseException) -> None:
    """Mark a span as failed, with the exception as a span event.

    `with tracer.start_as_current_span(...)` does this by itself for an
    exception raised inside the block; this is for errors we catch.
    """
    span.record_exception(error)
    span.set_status(Status(StatusCode.ERROR, f"{type(error).__name__}: {error}"))
