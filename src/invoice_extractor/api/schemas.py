"""Response models: what the API shows to clients.

Separate from the ORM models on purpose: internal columns (tenant_id,
storage_key, sha256) never leak, and the database can change without
breaking the API contract.
"""

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict

from invoice_extractor.domain.models import DocumentStatus, ExtractedDocument
from invoice_extractor.domain.validation import ValidationIssue
from invoice_extractor.review.models import StoredReview


class DocumentOut(BaseModel):
    # from_attributes: build it directly from a SQLAlchemy Document object.
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    filename: str
    content_type: str
    size_bytes: int
    status: DocumentStatus
    # Typed with the domain models (not plain dicts): the OpenAPI docs show
    # the exact shape, and the JSONB content is checked again on the way out.
    extracted_data: ExtractedDocument | None
    issues: list[ValidationIssue] | None
    error_message: str | None
    model: str | None
    # The review agent's verdict and corrections, if it ran (ADR 0015).
    review: StoredReview | None
    created_at: datetime
    updated_at: datetime


class DocumentList(BaseModel):
    # An envelope, not a bare list: fields like `total` or a cursor can be
    # added later without breaking clients.
    items: list[DocumentOut]
    limit: int
    offset: int
