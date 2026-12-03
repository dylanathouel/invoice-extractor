# ADR 0018: Distributed tracing with OpenTelemetry

## Status
Accepted (2026-12-03)

## Context
One document goes through two processes and three external systems: the
API (Postgres, RabbitMQ), then a worker (Postgres, Claude, the review agent
with several Claude calls and tools). When a document is slow or fails,
logs say what happened in each process, not how the steps connect or where
the time went. A trace does: one tree of spans (name, duration,
attributes, parent) across processes.

## Decision 1: OpenTelemetry, exported with OTLP, Jaeger locally
OpenTelemetry is the vendor-neutral standard: the code creates spans with
its API, an exporter sends them over OTLP to any backend. Locally Jaeger
(docker compose, `http://localhost:16686`); on AWS (phase 7) the
CloudWatch / X-Ray OTLP endpoint or an ADOT collector. Changing backend is
one variable: `OTEL_EXPORTER_OTLP_ENDPOINT`.

Off by default: without the endpoint no provider is installed and every
span call is a no-op. `BatchSpanProcessor` exports from a background
thread: a request never waits for the tracing backend, and a backend that
is down loses spans, never requests.

Dependencies: `opentelemetry-sdk` and `opentelemetry-exporter-otlp-proto-http`
(already pulled by `fastapi[standard]`, now declared because we import them).

## Decision 2: what creates which span
| Span | Who |
|---|---|
| `POST /documents`, `GET ...` | FastAPI 0.162, built in: uses the global provider, continues a caller's `traceparent` |
| `SELECT`, `INSERT`, ... | ours: `trace_sql`, SQLAlchemy engine events |
| `publish documents.extract` (PRODUCER) | ours, in the publisher |
| `process documents.extract` (CONSUMER) | ours, in the worker |
| `extract_document` | ours: model and cost in dollars |
| `anthropic.messages.create` | the Anthropic SDK, built in: model, tokens, request id |
| `invoke_agent review`, `execute_tool <name>` | ours, in the review agent loop |

Names and attributes follow the OpenTelemetry semantic conventions
(`messaging.*`, `db.*`, `gen_ai.*`): backends know how to display them.
Our own attributes use the `app.` prefix.

SQL: OpenTelemetry's SQLAlchemy instrumentation refuses SQLAlchemy 2.1
(found by a real run: it logs an error and does nothing). Rather than
force it with an unsupported flag, `trace_sql` listens to SQLAlchemy's
public events (`before_cursor_execute`, `after_cursor_execute`,
`handle_error`): 30 lines, what the instrumentation does inside. Only the
statement is recorded, never the parameters (tenant data, key hashes).

LLM calls: the Anthropic SDK records metadata only by default (model,
tokens, timing, ids), never prompts or answers. Kept that way: invoices
hold personal data, and the tracing backend has its own access rules and
retention.

## Decision 3: the trace crosses RabbitMQ in the message headers
HTTP has a standard header for this (`traceparent`, W3C Trace Context);
AMQP has none built in. `message_properties()` injects the current context
into the message headers; the worker extracts it and starts its CONSUMER
span as a child of the PRODUCER span. A retry is published inside the
failed attempt's span: all attempts of one document are one trace.

The worker runs the job in a thread: the context is copied into it
(`copy_context().run`, ADR 0017), otherwise the job's spans would start new,
unrelated traces.

Options for messaging: the contrib `opentelemetry-instrumentation-pika`
(patches pika); rejected for a dependency that would hide 10 lines we can
read and test.

## Consequences
- One trace shows: upload 110 ms, queue wait, extraction 3.2 s of which
  3.17 s is the Claude call, cost $0.0225.
- Every log line inside a span carries its `trace_id` (ADR 0017).
- No metrics yet (request rate, latency percentiles, queue depth): the
  cost ledger (ADR 0019) covers the business numbers; CloudWatch metrics
  come with phase 7.
