"""Application settings, read from environment variables and the `.env` file.

Real values live in `.env` (gitignored). `.env.example` lists the names only.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # SecretStr hides the value in logs and error messages: printing the
    # settings shows '**********' instead of the key.
    # Optional here so that tools that never call the LLM (migrations, tests)
    # do not need it; the extractor checks it is set before use.
    anthropic_api_key: SecretStr | None = None
    extraction_model: str = "claude-opus-5-5"
    # Review agent for needs_review documents (ADR 0015). Off = the worker
    # leaves them for a human, as before.
    review_enabled: bool = True
    review_model: str = "claude-opus-5-5"

    # Local Postgres from docker-compose.yml (port 5434). psycopg 3 driver.
    database_url: str = "postgresql+psycopg://invoice:invoice@localhost:5434/invoice"

    # Local RabbitMQ from docker-compose.yml. "%2F" is the default virtual
    # host "/", URL-encoded.
    rabbitmq_url: str = "amqp://invoice:invoice@localhost:5672/%2F"

    # Where uploaded files are stored on disk (gitignored). S3 in phase 7.
    storage_dir: Path = Path("storage")
    max_upload_bytes: int = 10 * 1024 * 1024  # 10 MB

    # Observability (ADR 0017, 0018). JSON logs in containers, text locally.
    log_level: str = "INFO"
    log_format: Literal["text", "json"] = "text"
    # The standard OpenTelemetry variable name. Empty = tracing off.
    # Jaeger from docker-compose.yml: http://localhost:4318
    otel_exporter_otlp_endpoint: str | None = None


@lru_cache
def get_settings() -> Settings:
    """Read the settings once and reuse them (the .env file is read once)."""
    return Settings()
