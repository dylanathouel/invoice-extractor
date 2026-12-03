# invoice-extractor

[![CI](https://github.com/dylanathouel/invoice-extractor/actions/workflows/ci.yml/badge.svg)](https://github.com/dylanathouel/invoice-extractor/actions/workflows/ci.yml)

AI document extraction platform for Israeli financial documents: tax invoices
and receipts (חשבונית מס, קבלה, חשבונית מס קבלה), in Hebrew and English.

A client uploads a document; the system extracts structured, validated data
with an LLM, asynchronously, with multi-tenant isolation. The project includes
a public benchmark measuring the field-level accuracy of several LLMs on
Hebrew documents.

**Status:** phases 1-6 done: HTTP API, RabbitMQ queue and worker (retries,
dead-letter queue, idempotency), LLM extraction, PostgreSQL, multi-tenant
API keys, CI (lint, tests, Docker images), evaluation harness and model
benchmark, a review agent for uncertain documents, an MCP server,
observability (JSON logs, OpenTelemetry traces, LLM cost per tenant). See
[docs/PLAN.md](docs/PLAN.md) for the roadmap and [docs/adr/](docs/adr/) for
architecture decisions.

## Benchmark
Field-level accuracy of Claude models on 30 fictitious Hebrew and English
documents (clean, scanned, till receipts, traps). Full tables:
[eval/RESULTS.md](eval/RESULTS.md); what the mistakes mean:
[eval/ANALYSIS.md](eval/ANALYSIS.md).

| Model | Field accuracy | Exact documents | Cost / document |
|---|---|---|---|
| Claude Opus 5.5 | 100.0% | 30/30 | $0.020 |
| Claude Sonnet 5.5 | 100.0% | 30/30 | $0.010 |
| Claude Haiku 5.5 | 99.5% | 28/30 | $0.0006 |

```bash
uv run invoice-extractor eval run --model claude-haiku-5-5 --max-cost 1   # paid
uv run invoice-extractor eval compare eval/baselines/claude-haiku-5-5.json eval/runs/<run>.json
```

## Use it from an AI assistant (MCP)
`invoice-extractor mcp` is an MCP server: Claude Desktop, Claude Code or an
IDE can upload documents and read the results with your tenant API key
([ADR 0016](docs/adr/0016-mcp-server.md)). With Claude Code:

```bash
claude mcp add invoice-extractor \
  -e INVOICE_API_KEY=<your key> -e INVOICE_API_URL=http://127.0.0.1:8000 \
  -e INVOICE_MCP_ROOT=$PWD/samples \
  -- uv run --directory $PWD invoice-extractor mcp
```

Then ask: *"Upload tax_invoice_with_issues.png and tell me what is wrong."*
Uploads are limited to `INVOICE_MCP_ROOT`.

## Observability
- **Logs**: one JSON object per line in containers (`LOG_FORMAT=json`),
  with `request_id`, `tenant_id`, `document_id` and `trace_id` on every
  line. Each response has an `X-Request-ID` header
  ([ADR 0017](docs/adr/0017-structured-logs.md)).
- **Traces**: OpenTelemetry, one trace per document from the upload to the
  Claude call, across RabbitMQ ([ADR 0018](docs/adr/0018-distributed-tracing.md)).
  With `docker compose --profile app`, open Jaeger at http://localhost:16686.
  For a uv-run app: `docker compose --profile observability up -d` and
  `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318` in `.env`.
- **Cost per tenant**: every LLM call (failed ones too) is recorded with its
  tokens and cost ([ADR 0019](docs/adr/0019-llm-cost-ledger.md)).

```
POST /documents [api] 110ms
  publish documents.extract [api]
    process documents.extract [worker] 3240ms
      extract_document [worker] 3171ms   cost_usd=0.022544
        anthropic.messages.create [worker] 3170ms   input_tokens=4716
```

```bash
curl -H "X-API-Key: $API_KEY" "http://127.0.0.1:8000/usage?month=2026-12"  # one tenant
uv run invoice-extractor usage --month 2026-12                             # all tenants
```

## Stack
Python (uv), FastAPI, Pydantic, PostgreSQL, SQLAlchemy, Alembic, Docker,
RabbitMQ / SQS, pytest, GitHub Actions, OpenTelemetry, AWS, Terraform.

## Run it locally
Requirements: [uv](https://docs.astral.sh/uv/), Docker, an Anthropic API key.

```bash
uv sync                                   # install dependencies
cp .env.example .env                      # then set ANTHROPIC_API_KEY
docker compose up -d --wait               # PostgreSQL 17 (5434) + RabbitMQ (5672)
uv run alembic upgrade head               # create the tables
uv run invoice-extractor create-tenant "Acme Ltd"   # prints an API key, once

# Two processes, two terminals:
uv run fastapi dev src/invoice_extractor/api/app.py # API: http://127.0.0.1:8000/docs
uv run invoice-extractor worker                     # worker: runs the extractions
```

```
client --POST--> API --message--> RabbitMQ --> worker --> Claude (extraction)
   ^              |                               |   \-> review agent if issues
   +--GET poll----+------------ PostgreSQL <------+
```

A document with business issues (`needs_review`) goes to the review agent
([ADR 0015](docs/adr/0015-review-agent.md)): an LLM with tools re-reads it,
fixes misread values (then the document is `completed`) or explains the
real problems for a human. `uv run invoice-extractor review --pending`
reviews the ones it missed.

RabbitMQ management UI: http://localhost:15672 (invoice / invoice).
Failed messages end in `documents.extract.dlq`; once the cause is fixed:
`uv run invoice-extractor dlq-replay`.

Upload a document, then poll its status:

```bash
curl -i -H "X-API-Key: $API_KEY" -F "file=@samples/tax_invoice_clean.png" \
  http://127.0.0.1:8000/documents
# 202 Accepted, Location: /documents/<id>
curl -H "X-API-Key: $API_KEY" http://127.0.0.1:8000/documents/<id>
# status: pending -> processing -> completed | needs_review | failed
# Same file again: 200 with the existing document (no second extraction).
```

Or run the whole application in containers (same image for API, worker
and migrations; the worker reads `ANTHROPIC_API_KEY` from `.env`):

```bash
docker compose --profile app up -d --build --wait   # API on http://127.0.0.1:8001
docker compose exec api invoice-extractor create-tenant "Acme Ltd"
```

Extract one file without the API or the database:

```bash
uv run invoice-extractor extract samples/tax_invoice_clean.png
```

`samples/` contains fictitious invoices generated by `scripts/make_samples.py`.

## Tests
```bash
docker compose up -d --wait          # Postgres + RabbitMQ for integration tests
uv run pytest                        # everything (~10 s)
uv run pytest -m "not integration"   # unit tests only, no Docker needed (~1 s)
uv run pytest --cov                  # with coverage (must stay >= 90 %)
uv run ruff check . && uv run ruff format --check .
```

Tests never call the LLM (fake extractor). Integration tests run against a
separate `invoice_test` database (each test in a rolled-back transaction)
and on RabbitMQ queues with unique names, deleted after each test. Without
Docker they are skipped locally; in CI (`REQUIRE_SERVICES=1`) they must run.
See [ADR 0012](docs/adr/0012-test-strategy.md).

CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs lint, the
full test suite with real services, a migration check, and builds the Docker
image (published to `ghcr.io/dylanathouel/invoice-extractor` from main).
