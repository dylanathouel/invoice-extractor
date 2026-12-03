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
- [ ] Annotated dataset
- [ ] Per-field accuracy
- [ ] Regression checks
- [ ] Model comparison (public benchmark)
- [ ] Error analysis

## Phase 5 — Agent and MCP
- [ ] Agent for uncertain cases
- [ ] MCP server

## Phase 6 — Observability
- [ ] Structured logs
- [ ] Traces (OpenTelemetry)
- [ ] LLM call tracing
- [ ] Cost per tenant

## Phase 7 — AWS with Terraform
- [ ] S3, SQS, RDS, Secrets Manager
- [ ] ECS (API, worker) and/or Lambda
- [ ] CloudWatch

## Phase 8 — Optional
- [ ] Local Kubernetes
