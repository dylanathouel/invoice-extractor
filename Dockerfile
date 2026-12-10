# syntax=docker/dockerfile:1
# One image for the three roles; only the command changes (ADR 0013):
#   API (default):  uvicorn invoice_extractor.api.app:app ...
#   worker:         invoice-extractor worker
#   migrations:     alembic upgrade head

# ---- Stage 1: build the virtual environment ---------------------------------
FROM python:3.13-slim AS builder

# uv, copied from its official image (pinned version, no curl | sh).
COPY --from=ghcr.io/astral-sh/uv:0.11.19 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0

WORKDIR /app

# Dependencies first, without our code: this layer stays cached until
# uv.lock changes, so editing a .py file does not reinstall everything.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-dev --no-install-project

# Then our code. --no-editable: the package is copied into .venv, so the
# runtime stage needs .venv only, not src/.
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

# ---- Stage 2: runtime --------------------------------------------------------
# Same base image (the venv points to its Python), but no uv, no build cache,
# no source tree, no dev dependencies: smaller and less to attack.
FROM python:3.13-slim

# Never run as root: a bug in the app must not own the container.
RUN useradd --create-home --uid 1000 app

WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY alembic.ini ./
COPY migrations ./migrations
RUN mkdir storage && chown app:app storage

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1

USER app
EXPOSE 8000

# Exec form (JSON list): the process is PID 1 and receives SIGTERM directly,
# which the worker needs for its graceful shutdown.
CMD ["uvicorn", "invoice_extractor.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
