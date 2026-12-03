"""Database engine and session factory."""

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker


def create_session_factory(database_url: str) -> sessionmaker[Session]:
    """One engine (connection pool) per process; one session per unit of work.

    pool_pre_ping checks a pooled connection before using it, so a connection
    closed by Postgres (restart, idle timeout) is replaced instead of failing.
    """
    engine = create_engine(database_url, pool_pre_ping=True)
    return sessionmaker(bind=engine, expire_on_commit=False)
