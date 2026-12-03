"""HTTP routes.

Routes are plain `def`, not `async def`: SQLAlchemy and file I/O here are
blocking. FastAPI runs `def` routes in a thread pool, so a slow query does
not freeze the event loop for every other request.
"""

import hashlib
import logging
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Annotated

from fastapi import (
    APIRouter,
    HTTPException,
    Query,
    Response,
    UploadFile,
    status,
)
from sqlalchemy.exc import IntegrityError

from invoice_extractor.api.dependencies import (
    QueueDep,
    SessionDep,
    SettingsDep,
    StorageDep,
    TenantDep,
)
from invoice_extractor.api.schemas import (
    DocumentList,
    DocumentOut,
    UsageLine,
    UsageReport,
)
from invoice_extractor.db import repository
from invoice_extractor.db.models import Document
from invoice_extractor.domain.models import DocumentStatus
from invoice_extractor.extraction.base import MEDIA_TYPES
from invoice_extractor.messaging.publisher import QueueUnavailableError
from invoice_extractor.pricing import PRICES_AS_OF
from invoice_extractor.usage import MONTH_PATTERN, month_bounds

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/health")
def health() -> dict[str, str]:
    """Liveness check: the process answers. Used by Docker / load balancers."""
    return {"status": "ok"}


@router.post(
    "/documents",
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        200: {"description": "Same file already uploaded: the existing document"},
        503: {
            "description": "Queue unavailable: the document is failed, upload it again"
        },
    },
)
def upload_document(
    file: UploadFile,
    response: Response,
    tenant: TenantDep,
    session: SessionDep,
    storage: StorageDep,
    queue: QueueDep,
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

    # Idempotent upload (ADR 0011): the same file twice is one document and
    # one LLM bill. A client that retries after a timeout is safe.
    sha256 = hashlib.sha256(data).hexdigest()
    existing = repository.find_active_duplicate(session, tenant.id, sha256)
    if existing is not None:
        return _existing_document(response, existing)

    document_id = uuid.uuid4()
    # The client's filename is stored for display only. It is never part of
    # the storage path (it could contain "../").
    storage_key = f"{tenant.id}/{document_id}{suffix}"

    # File first, then the database row. If the commit fails we keep an
    # orphan file (harmless); the other order could leave a row with no file.
    storage.save(storage_key, data)
    try:
        document = repository.add_document(
            session,
            document_id=document_id,
            tenant_id=tenant.id,
            filename=(file.filename or "")[:255],
            content_type=MEDIA_TYPES[suffix],
            size_bytes=len(data),
            sha256=sha256,
            storage_key=storage_key,
        )
        session.commit()
    except IntegrityError:
        # The same file uploaded twice at the same moment: both passed the
        # check above, the unique index stopped the second one.
        session.rollback()
        storage.delete(storage_key)
        existing = repository.find_active_duplicate(session, tenant.id, sha256)
        if existing is None:
            raise
        return _existing_document(response, existing)

    # After the commit: the worker must find the row when the message arrives.
    try:
        queue.publish(document_id)
    except QueueUnavailableError:
        # The row exists but no message will ever process it. Mark it failed
        # (the client sees why, and the unique index lets it upload again)
        # rather than leave it pending forever (ADR 0009).
        logger.exception("Could not queue document %s", document_id)
        document.status = DocumentStatus.FAILED
        document.error_message = "Could not queue the document: upload it again"
        session.commit()
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Processing queue unavailable, try again later",
        ) from None

    response.headers["Location"] = f"/documents/{document_id}"
    return DocumentOut.model_validate(document)


def _existing_document(response: Response, document: Document) -> DocumentOut:
    response.status_code = status.HTTP_200_OK
    response.headers["Location"] = f"/documents/{document.id}"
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


@router.get("/usage")
def get_usage(
    tenant: TenantDep,
    session: SessionDep,
    month: Annotated[
        str | None,
        Query(pattern=MONTH_PATTERN, description="YYYY-MM (UTC). Default: this month"),
    ] = None,
) -> UsageReport:
    """What your documents cost in LLM calls this month (ADR 0019)."""
    month, start, end = month_bounds(month)
    lines = [
        UsageLine.model_validate(row)
        for row in repository.tenant_usage(session, tenant.id, start, end)
    ]
    return UsageReport(
        month=month,
        total_cost_usd=sum((line.cost_usd for line in lines), Decimal(0)),
        calls=sum(line.calls for line in lines),
        unpriced_calls=sum(line.unpriced_calls for line in lines),
        prices_as_of=PRICES_AS_OF,
        lines=lines,
    )
