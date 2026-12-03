# Plan

Tick `[x]` when a step is done. Add short notes (date, ADR link) when useful.

## Phase 0 — Setup
- [x] `uv init --package`, Python 3.12
- [x] Add dependencies (runtime + dev group: pytest, ruff)
- [x] `CLAUDE.md` and `docs/PLAN.md`
- [x] ADR 0001 — invoice schema and validation (`docs/adr/0001-invoice-schema-and-validation.md`)
- [x] `.gitignore`: `.env`, `data/`, tool caches
- [x] `.env.example` and `data/` folder
- [x] README (one-paragraph pitch)
- [x] Initial commit
- [x] GitHub repo + first push

## Phase 1 — Core
- [x] (a) Pydantic models + business rules in `domain/`, with tests
  - [x] `ExtractedDocument` model + enums, shape tests ([ADR 0002](adr/0002-required-but-nullable-fields.md))
  - [x] Date-based rules: `vat_rate_at(date)`, `allocation_threshold_at(date)` ([ADR 0003](adr/0003-time-based-rules-as-tables.md))
  - [x] VAT number check digit
  - [x] `validate_business(doc) -> list[ValidationIssue]` ([ADR 0004](adr/0004-validation-issues-as-structured-objects.md))
- [x] (b) LLM extraction, output validated by Pydantic ([ADR 0005](adr/0005-llm-access-and-structured-output.md))
  - [x] Settings (`.env`, `SecretStr`) + `anthropic` SDK
  - [x] `Extractor` protocol + `ClaudeExtractor` (structured output)
  - [x] Tests with a fake client (no API call)
  - [x] Real run on fictitious invoices (`samples/`, CLI `invoice-extractor extract`)
- [x] (c) PostgreSQL with Docker + SQLAlchemy + Alembic migrations
  - [x] `docker-compose.yml` (Postgres 17, port 5434, `invoice` + `invoice_test` databases)
  - [x] ORM models `Tenant`, `Document` ([ADR 0006](adr/0006-database-schema.md))
  - [x] First Alembic migration
  - [x] Repository with tenant filter + hashed API keys ([ADR 0007](adr/0007-multi-tenant-isolation.md))
  - [x] Repository tests on a real Postgres (rolled-back transaction per test)
- [x] (d) FastAPI endpoints + file storage ([ADR 0008](adr/0008-async-upload-api-and-file-storage.md))
  - [x] `FileStorage` protocol + `LocalFileStorage`
  - [x] `process_document` job (pending -> processing -> completed / needs_review / failed)
  - [x] `POST /documents` (202), `GET /documents/{id}`, `GET /documents`, `GET /health`, API key auth
  - [x] CLI `create-tenant`
  - [x] API tests (dependency overrides, tenant isolation) + real end-to-end run

## Phase 2 — Async
- [x] Split API and worker (`invoice-extractor worker`, graceful SIGTERM) ([ADR 0009](adr/0009-rabbitmq-queue-and-worker.md))
- [x] Message queue (RabbitMQ 4, quorum queues, pika, publisher confirms)
- [x] Retries: permanent vs temporary errors, TTL retry queues 10 s / 60 s / 300 s ([ADR 0010](adr/0010-retries-and-dead-letter-queue.md))
- [x] Idempotency: atomic claim + upload dedupe by content hash ([ADR 0011](adr/0011-idempotency.md))
- [x] Dead-letter queue + `invoice-extractor dlq-replay`
- [x] Tests against a real RabbitMQ + end-to-end pipeline tests

## Phase 3 — Tests and CI/CD
- [x] Test strategy (unit / integration), auto `integration` marker, `REQUIRE_SERVICES`, coverage >= 90 % ([ADR 0012](adr/0012-test-strategy.md))
- [x] Missing tests: CLI, upload race, real dependencies (coverage 87 % -> 99 %)
- [x] GitHub Actions: lint, tests with Postgres + RabbitMQ, migration check ([ADR 0013](adr/0013-ci-and-container-images.md))
- [x] Dockerfile (multi-stage, non-root, one image for API / worker / migrations)
- [x] Compose `app` profile: whole app in containers
- [x] Build multi-arch images, publish to ghcr.io on main; Dependabot

## Phase 4 — Evaluation
- [x] Annotated dataset: 30 synthetic documents, generated with their ground truth (`scripts/make_dataset.py`, [ADR 0014](adr/0014-evaluation-harness.md))
- [x] Per-field accuracy: 4 kinds of mistakes, same-decision rate, Wilson interval (`evaluation/`)
- [x] Cost per call: `Extraction(document, model, usage)` + dated price table (`pricing.py`)
- [x] Regression checks: `eval compare` with tolerance, manual GitHub workflow `eval.yml`
- [x] Model comparison: Opus / Sonnet / Haiku 5.5 (`eval/RESULTS.md`, ~$2.60 spent in total)
- [x] Error analysis (`eval/ANALYSIS.md`); hard cases added after a ceiling effect

## Phase 5 — Agent and MCP
- [x] Review agent for needs_review documents: tools, own loop, "agent proposes, rules decide" ([ADR 0015](adr/0015-review-agent.md))
- [x] `documents.review` audit trail (migration), API field, `review --pending`
- [x] Agent evaluation: 10 scenarios (`eval review`, Opus and Haiku 10/10)
- [x] MCP server: thin client of the API, 4 tools, upload folder restriction ([ADR 0016](adr/0016-mcp-server.md))

## Phase 6 — Observability
- [x] Structured logs: JSON lines, request/tenant/document context, `X-Request-ID` ([ADR 0017](adr/0017-structured-logs.md))
- [x] Traces (OpenTelemetry): FastAPI, SQL, RabbitMQ propagation, Jaeger in compose ([ADR 0018](adr/0018-distributed-tracing.md))
- [x] LLM call tracing: SDK spans under ours, agent and tool spans, cost on the span
- [x] Cost per tenant: `llm_calls` ledger (failed calls too), `GET /usage`, `usage` command ([ADR 0019](adr/0019-llm-cost-ledger.md))

## Phase 7 — AWS with Terraform
- [ ] S3, SQS, RDS, Secrets Manager
- [ ] ECS (API, worker) and/or Lambda
- [ ] CloudWatch

## Phase 8 — Optional
- [ ] Local Kubernetes
