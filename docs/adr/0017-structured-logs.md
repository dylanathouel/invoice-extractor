# ADR 0017: Structured JSON logs with a request and document context

## Status
Accepted (2026-12-03)

## Context
Until now every process logged plain text lines. With one API, several
workers and many tenants, the questions an on-call engineer asks are "show
me every line about document X" or "every error for tenant Y in the last
hour". On text lines that means regular expressions; on JSON lines a log
platform (CloudWatch Logs Insights, Loki, Datadog) filters on fields.

## Decision 1: one JSON object per line, standard library only
`observability/logs.py` adds a JSON formatter to Python's `logging`.
Fields: `timestamp` (UTC, ISO 8601), `level`, `logger`, `message`, the
context fields (below), any `extra={...}` field, and the whole traceback in
one `exception` field (a multi-line traceback in plain text becomes one log
event per line in most platforms).

Options:
- **Standard library formatter** (chosen): one small module, no dependency,
  every existing `logger.info(...)` call keeps working.
- structlog: the reference library for structured logs in Python, nicer
  API (`log.info("handled", status=...)`). One more dependency and a second
  logging style next to the libraries' own `logging` calls.
- OpenTelemetry logs signal (export logs with OTLP, like traces): still
  young in Python; stdout JSON is what containers, ECS and CloudWatch
  expect anyway.

`LOG_FORMAT=json` in containers (docker-compose.yml), `text` by default
locally: a developer reads a terminal, a machine reads JSON. Logs go to
stderr: stdout is for command output and for the MCP protocol.

uvicorn's own lines go through the same handler (one format per process),
and its access log is replaced by ours.

## Decision 2: the context is set once, in a ContextVar
`log_context(document_id=...)` adds fields to every line written inside the
block. The worker sets `document_id` per message; the API middleware sets
`request_id` per request; authentication adds `tenant_id`. A `ContextVar`
gives each thread and each asyncio task its own value: two requests handled
at the same time never mix their ids.

Two traps, both handled and tested:
- A new thread starts with an empty context. The worker runs the job in a
  thread pool: it submits `contextvars.copy_context().run(job)` so the job
  keeps the document id (and the current span, see ADR 0018).
- FastAPI runs each sync dependency and the route in separate thread pool
  calls, each with a COPY of the request context: a value set in one copy
  is invisible to the others. `bind(tenant_id=...)` therefore updates the
  request's dict in place, and does nothing outside a `log_context` block
  (nothing would ever clear it).

## Decision 3: request id and access line
Every response has an `X-Request-ID` header. A client may send its own (to
follow a request across its systems and ours); anything longer than 64
characters or outside `[A-Za-z0-9._-]` is replaced (log injection). One
access line per request with method, path, status, duration, request id
and tenant id. Health checks are logged at DEBUG: the container healthcheck
calls them every 5 seconds.

Every line written inside a span also carries `trace_id` and `span_id`:
from a log line to its trace in one click (ADR 0018).

## Consequences
- In CloudWatch Logs Insights (phase 7):
  `fields @timestamp, message | filter document_id = "..." | sort @timestamp`.
- Never log secrets or document content: the context holds ids only.
