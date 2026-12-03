"""ORM models: how documents and tenants are stored in PostgreSQL (ADR 0006, 0007)."""

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from invoice_extractor.db.base import Base
from invoice_extractor.domain.models import DocumentStatus


class Tenant(Base):
    """A client of the platform. Every document belongs to exactly one tenant."""

    __tablename__ = "tenants"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    # SHA-256 of the API key. The key itself is shown once and never stored,
    # so a database leak does not leak usable keys.
    api_key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    documents: Mapped[list["Document"]] = relationship(back_populates="tenant")


class Document(Base):
    """One uploaded file and the result of its extraction."""

    __tablename__ = "documents"
    __table_args__ = (
        # Every query filters by tenant first (ADR 0007); list newest first.
        Index("ix_documents_tenant_id_created_at", "tenant_id", "created_at"),
        # A tenant cannot have the same file twice, unless the first one failed
        # (ADR 0011). Partial unique index: failed rows are left out, so the
        # client can upload the file again. Also serves the duplicate lookup.
        Index(
            "uq_documents_tenant_id_sha256_active",
            "tenant_id",
            "sha256",
            unique=True,
            postgresql_where=text("status <> 'failed'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"))

    # The uploaded file
    filename: Mapped[str] = mapped_column(String(255))  # as sent by the client
    content_type: Mapped[str] = mapped_column(String(100))
    size_bytes: Mapped[int]
    sha256: Mapped[str] = mapped_column(String(64))
    storage_key: Mapped[str] = mapped_column(String(512))  # where the bytes are

    # Processing state. Stored as a VARCHAR + CHECK, not a Postgres ENUM type:
    # adding a status later is a simple migration (ADR 0006).
    status: Mapped[DocumentStatus] = mapped_column(
        Enum(
            DocumentStatus,
            native_enum=False,
            create_constraint=True,
            length=20,
            values_callable=lambda enum: [member.value for member in enum],
            name="document_status",
        ),
        default=DocumentStatus.PENDING,
    )

    # The result. JSONB: the shape is owned by the Pydantic models
    # (ExtractedDocument, ValidationIssue), not duplicated in columns (ADR 0006).
    extracted_data: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    issues: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB)
    error_message: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(String(100))  # which LLM extracted it
    # The review agent's answer and what it changed, for needs_review
    # documents (ADR 0015). The shape is owned by StoredReview.
    review: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    reviewed_at: Mapped[datetime | None]

    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now()
    )

    tenant: Mapped[Tenant] = relationship(back_populates="documents")


class LlmPurpose(StrEnum):
    EXTRACTION = "extraction"
    REVIEW = "review"


class LlmCall(Base):
    """One billed LLM job (an extraction, or a whole review loop): the cost ledger.

    Append-only (ADR 0019): a row is never updated, only added. The cost per
    tenant is a SUM over these rows. Failed calls are recorded too: a model
    answer that did not match the schema was billed all the same.
    """

    __tablename__ = "llm_calls"
    __table_args__ = (
        # The usage report: one tenant, one period.
        Index("ix_llm_calls_tenant_id_created_at", "tenant_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"))
    document_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("documents.id"))
    purpose: Mapped[str] = mapped_column(String(20))  # an LlmPurpose
    model: Mapped[str] = mapped_column(String(100))  # the model that answered
    succeeded: Mapped[bool]

    # Tokens are the source of truth; the cost is derived from them with the
    # price of the day, and stored: prices change, a bill must not.
    input_tokens: Mapped[int]
    output_tokens: Mapped[int]
    cache_read_input_tokens: Mapped[int]
    cache_creation_input_tokens: Mapped[int]
    # NULL = model not in the price table: "unknown", never "free".
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))

    # With time zone: a billing month must mean the same thing whatever the
    # time zone of the server or of the person reading the report.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
