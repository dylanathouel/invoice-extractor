"""Alembic environment: how migrations connect to the database."""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from invoice_extractor.config import get_settings
from invoice_extractor.db import models  # noqa: F401  (registers the tables)
from invoice_extractor.db.base import Base

config = context.config

if config.config_file_name is not None:
    # disable_existing_loggers=False: do not silence loggers created before
    # (the application, pytest) when migrations run from code.
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# Autogenerate compares the database with these tables.
target_metadata = Base.metadata

# URL set by the caller (tests), otherwise the application settings.
if not config.get_main_option("sqlalchemy.url"):
    config.set_main_option("sqlalchemy.url", get_settings().database_url)


def run_migrations_offline() -> None:
    """Generate SQL without connecting (alembic upgrade head --sql)."""
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Connect to the database and apply migrations."""
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
