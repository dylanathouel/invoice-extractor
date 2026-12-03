# ADR 0013: CI with GitHub Actions and container images

## Status
Accepted (2026-12-03)

## Context
Checks must run on every change, not only when someone remembers. And the
application must be packaged in a way that runs the same on a laptop, in CI
and on AWS (phase 7).

## Decision 1: GitHub Actions, three jobs
`.github/workflows/ci.yml`, on every push to main and every pull request:
1. **Lint**: `uv sync --locked` (fails if `uv.lock` does not match
   `pyproject.toml`), `ruff check`, `ruff format --check`.
2. **Tests**: Postgres 17 and RabbitMQ 4 as service containers, the whole
   suite with `REQUIRE_SERVICES=1` and coverage, then `alembic upgrade head`
   + `alembic check` (fails if a model changed without a migration).
3. **Image**: only if 1 and 2 pass. Builds the Docker image for amd64 and
   arm64; publishes it to GitHub Container Registry only for commits on main.

GitHub Actions rather than another CI: the code is on GitHub, it is free for
public repositories, and it is what most job ads mention. AWS CodePipeline /
CodeBuild do the same job inside AWS (exam topic), at a cost.

Security of the pipeline:
- `permissions: contents: read` by default; only the image job may write
  packages, with the temporary `GITHUB_TOKEN` (no stored secret).
- Third-party actions are pinned to a commit SHA, not a tag (a tag can be
  moved to malicious code, as happened to a popular action in 2025).
  Dependabot proposes updates as pull requests, which the CI tests.
- `persist-credentials: false`: the git token is not left on disk for
  later steps.

## Decision 2: one image, three roles
The same image runs the API (default command), the worker
(`invoice-extractor worker`) and the migrations (`alembic upgrade head`).
One build, one version number: the worker can never run different code
than the API.

The Dockerfile:
- **Multi-stage**: stage 1 has uv and builds `.venv`; stage 2 copies only
  `.venv`, `alembic.ini` and `migrations/`. No uv, no source, no dev tools in
  production.
- **Layer caching**: dependencies are installed before the code is copied,
  so a code change rebuilds in seconds.
- **Non-root user** (uid 1000).
- **Exec-form CMD**: the process is PID 1 and gets SIGTERM directly
  (needed by the worker's graceful shutdown).
- **`.dockerignore` as an allowlist**: everything is excluded except the
  files listed. `.env`, `data/` (real invoices) and `storage/` can never end
  up in an image, even if new secret files appear later.

Migrations run as a separate one-off container before the API and worker
start (`migrate` service in Compose; a one-off ECS task in phase 7), not at
API start-up: with several API replicas, they would race each other.

## Decision 3: tags and registry
- `sha-<commit>`: immutable, says exactly which code is inside. What a
  deployment should reference.
- `latest`: moving pointer to the newest main build, for convenience only.
- GitHub Container Registry now (free, same permissions as the repository);
  Amazon ECR in phase 7.

## Consequences
Good:
- Every commit on main is linted, tested and packaged automatically.
- The image is small in surface (non-root, no tools) and runs on Intel and
  ARM (AWS Graviton is cheaper).

Trade-offs:
- arm64 is built under QEMU emulation: slower (a few minutes), cached.
- `fastapi[standard]` brings extras not needed in production (Sentry SDK,
  FastAPI Cloud CLI, ~25 MB). Kept for now: the `fastapi dev` command uses
  them; splitting runtime and dev extras is possible later.
- Base images use tags (`python:3.12-slim`), not digests: rebuilds pick up
  security patches, at the price of exact reproducibility. Dependabot
  watches them.
- No vulnerability scan of the image yet (e.g. Trivy, or Amazon Inspector
  on ECR in phase 7).
