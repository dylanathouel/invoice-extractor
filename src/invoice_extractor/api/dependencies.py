"""FastAPI dependencies: how a route gets its settings, database, storage...

Routes never build these objects themselves. They declare what they need
(`Depends(get_session)`), and tests replace them with
`app.dependency_overrides` (test database, temporary folder, fake LLM).
"""

from collections.abc import Iterator
from functools import lru_cache
from typing import Annotated

from fastapi import Depends, HTTPException, Security, status
from fastapi.security import APIKeyHeader
from sqlalchemy.orm import Session, sessionmaker

from invoice_extractor.config import Settings, get_settings
from invoice_extractor.db import repository
from invoice_extractor.db.models import Tenant
from invoice_extractor.db.session import create_session_factory
from invoice_extractor.extraction.base import Extractor
from invoice_extractor.extraction.claude import create_claude_extractor
from invoice_extractor.storage import FileStorage, LocalFileStorage


@lru_cache
def get_session_factory() -> sessionmaker[Session]:
    """One engine (and connection pool) for the whole process."""
    return create_session_factory(get_settings().database_url)


def get_session(
    factory: Annotated[sessionmaker[Session], Depends(get_session_factory)],
) -> Iterator[Session]:
    """One session per request, closed at the end of the request."""
    with factory() as session:
        yield session


def get_storage(settings: Annotated[Settings, Depends(get_settings)]) -> FileStorage:
    return LocalFileStorage(settings.storage_dir)


@lru_cache
def get_extractor() -> Extractor:
    """One LLM client for the whole process (it keeps HTTP connections open)."""
    return create_claude_extractor(get_settings())


# auto_error=False: we raise our own 401 with a clear message.
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def get_current_tenant(
    api_key: Annotated[str | None, Security(api_key_header)],
    session: Annotated[Session, Depends(get_session)],
) -> Tenant:
    """The tenant that owns the API key, or 401 (ADR 0007)."""
    tenant = repository.get_tenant_by_api_key(session, api_key) if api_key else None
    if tenant is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid API key",
            headers={"WWW-Authenticate": "API-Key"},
        )
    return tenant


# Short names for route signatures.
SettingsDep = Annotated[Settings, Depends(get_settings)]
SessionDep = Annotated[Session, Depends(get_session)]
SessionFactoryDep = Annotated[sessionmaker[Session], Depends(get_session_factory)]
StorageDep = Annotated[FileStorage, Depends(get_storage)]
ExtractorDep = Annotated[Extractor, Depends(get_extractor)]
TenantDep = Annotated[Tenant, Depends(get_current_tenant)]
