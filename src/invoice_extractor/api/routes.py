"""HTTP routes.

Routes are plain `def`, not `async def`: SQLAlchemy and file I/O here are
blocking. FastAPI runs `def` routes in a thread pool, so a slow query does
not freeze the event loop for every other request.
"""

import hashlib
import uuid
from pathlib import Path
from typing import Annotated

from fastapi import (
    APIRouter,
    BackgroundTasks,
    HTTPException,
    Query,
    Response,
    UploadFile,
    status,
)

from invoice_extractor.api.dependencies import (
    ExtractorDep,
    SessionDep,
    SessionFactoryDep,
    SettingsDep,
    StorageDep,
    TenantDep,
)
from invoice_extractor.api.schemas import DocumentList, DocumentOut
from invoice_extractor.db import repository
from invoice_extractor.extraction.base import MEDIA_TYPES
from invoice_extractor.processing import process_document

router = APIRouter()


@router.get("/health")
def health() -> dict[str, str]:
    """Liveness check: the process answers. Used by Docker / load balancers."""
    return {"status": "ok"}


@router.post("/documents", status_code=status.HTTP_202_ACCEPTED)
def upload_document(
    file: UploadFile,
    response: Response,
    background_tasks: BackgroundTasks,
    tenant: TenantDep,
    session: SessionDep,
    session_factory: SessionFactoryDep,
    storage: StorageDep,
    extractor: ExtractorDep,
    settings: SettingsDep,
) -> DocumentOut:
    """Upload a document. Returns at once (202); poll GET /documents/{id}."""
    # The type is decided by the extension WE support, never by the
    # Content-Type the client sends (it can say anything).
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in MEDIA_TYPES:
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            f"Unsupported file type. Allowed: {', '.join(sorted(MEDIA_TYPES))}",
        )

    # Read at most one byte more than the limit: enough to know the file is
    # too big, without loading a 2 GB upload into memory.
    data = file.file.read(settings.max_upload_bytes + 1)
    if len(data) > settings.max_upload_bytes:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE,
            f"File larger than {settings.max_upload_bytes} bytes",
        )
    if not data:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Empty file")

    document_id = uuid.uuid4()
    # The client's filename is stored for display only. It is never part of
    # the storage path (it could contain "../").
    storage_key = f"{tenant.id}/{document_id}{suffix}"

    # File first, then the database row. If the commit fails we keep an
    # orphan file (harmless); the other order could leave a row with no file.
    storage.save(storage_key, data)
    document = repository.add_document(
        session,
        document_id=document_id,
        tenant_id=tenant.id,
        filename=(file.filename or "")[:255],
        content_type=MEDIA_TYPES[suffix],
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        storage_key=storage_key,
    )
    session.commit()

    # Runs after the response is sent (ADR 0008). Replaced by a RabbitMQ
    # message in phase 2. It gets the factory, not this request's session:
    # the session is closed when the request ends.
    background_tasks.add_task(
        process_document, session_factory, storage, extractor, document_id
    )

    response.headers["Location"] = f"/documents/{document_id}"
    return DocumentOut.model_validate(document)


@router.get("/documents/{document_id}")
def get_document(
    document_id: uuid.UUID, tenant: TenantDep, session: SessionDep
) -> DocumentOut:
    document = repository.get_document(session, tenant.id, document_id)
    if document is None:
        # Same answer for "does not exist" and "belongs to another tenant" (ADR 0007).
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")
    return DocumentOut.model_validate(document)


@router.get("/documents")
def list_documents(
    tenant: TenantDep,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> DocumentList:
    documents = repository.list_documents(
        session, tenant.id, limit=limit, offset=offset
    )
    return DocumentList(
        items=[DocumentOut.model_validate(d) for d in documents],
        limit=limit,
        offset=offset,
    )
