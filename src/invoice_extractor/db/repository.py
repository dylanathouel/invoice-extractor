"""Data access functions. The only place that queries the tables.

Tenant isolation (ADR 0007): every function that reads documents for a client
takes a tenant_id and filters on it. A document of another tenant is "not
found", exactly like a document that does not exist.
"""

import hashlib
import secrets
import uuid
from datetime import datetime
from typing import NamedTuple

from sqlalchemy import Row, func, select, update
from sqlalchemy.orm import Session

from invoice_extractor.db.models import Document, LlmCall, Tenant
from invoice_extractor.domain.models import DocumentStatus
from invoice_extractor.extraction.base import Usage
from invoice_extractor.pricing import cost_usd


def hash_api_key(api_key: str) -> str:
    """SHA-256 of an API key, as stored in tenants.api_key_hash.

    A plain hash (no salt) is fine here: keys are 32 random bytes, so they
    cannot be guessed or found in a dictionary, unlike human passwords.
    """
    return hashlib.sha256(api_key.encode()).hexdigest()


def create_tenant(session: Session, name: str) -> tuple[Tenant, str]:
    """Create a tenant and return it with its API key (shown once, never stored)."""
    api_key = secrets.token_urlsafe(32)
    tenant = Tenant(name=name, api_key_hash=hash_api_key(api_key))
    session.add(tenant)
    session.flush()  # send the INSERT now, so tenant.id is set
    return tenant, api_key


def get_tenant_by_api_key(session: Session, api_key: str) -> Tenant | None:
    return session.scalar(
        select(Tenant).where(Tenant.api_key_hash == hash_api_key(api_key))
    )


def add_document(
    session: Session,
    *,
    document_id: uuid.UUID,
    tenant_id: uuid.UUID,
    filename: str,
    content_type: str,
    size_bytes: int,
    sha256: str,
    storage_key: str,
) -> Document:
    document = Document(
        id=document_id,
        tenant_id=tenant_id,
        filename=filename,
        content_type=content_type,
        size_bytes=size_bytes,
        sha256=sha256,
        storage_key=storage_key,
    )
    session.add(document)
    session.flush()
    session.refresh(document)  # load server defaults (status, created_at)
    return document


def get_document(
    session: Session, tenant_id: uuid.UUID, document_id: uuid.UUID
) -> Document | None:
    """A tenant's document, or None if it does not exist OR belongs to another tenant."""
    return session.scalar(
        select(Document).where(
            Document.id == document_id, Document.tenant_id == tenant_id
        )
    )


def list_documents(
    session: Session, tenant_id: uuid.UUID, *, limit: int, offset: int
) -> list[Document]:
    """A tenant's documents, newest first."""
    query = (
        select(Document)
        .where(Document.tenant_id == tenant_id)
        .order_by(Document.created_at.desc(), Document.id)
        .limit(limit)
        .offset(offset)
    )
    return list(session.scalars(query))


def find_active_duplicate(
    session: Session, tenant_id: uuid.UUID, sha256: str
) -> Document | None:
    """The tenant's document with the same content, unless it failed (ADR 0011)."""
    return session.scalar(
        select(Document).where(
            Document.tenant_id == tenant_id,
            Document.sha256 == sha256,
            Document.status != DocumentStatus.FAILED,
        )
    )


class Claim(NamedTuple):
    storage_key: str
    tenant_id: uuid.UUID  # who pays for the LLM call (ADR 0019)


def claim_document(session: Session, document_id: uuid.UUID) -> Claim | None:
    """Mark a document `processing` and return what the job needs, or None.

    One atomic UPDATE ... WHERE status IN (...) RETURNING (ADR 0011):
    Postgres checks the status and changes it in the same statement, with
    the row locked. A finished document (completed, needs_review, failed)
    is never claimed, so it never costs a second LLM call.
    `processing` can be claimed again on purpose: it means an earlier
    attempt died or failed, and the queue gave the message back.
    """
    row = session.execute(
        update(Document)
        .where(
            Document.id == document_id,
            Document.status.in_([DocumentStatus.PENDING, DocumentStatus.PROCESSING]),
        )
        .values(status=DocumentStatus.PROCESSING)
        .returning(Document.storage_key, Document.tenant_id)
    ).one_or_none()
    return None if row is None else Claim(*row)


def get_document_for_processing(
    session: Session, document_id: uuid.UUID, *, lock: bool = False
) -> Document | None:
    """Internal use by the processing job only: no tenant filter.

    The job receives a document id that our own code created; it never comes
    from a client request. Never call this from an API route.
    lock=True: SELECT ... FOR UPDATE, the row stays locked until the end of
    the transaction (two writers cannot both check-then-write).
    """
    return session.get(Document, document_id, with_for_update=lock)


def list_unreviewed(session: Session, limit: int = 100) -> list[uuid.UUID]:
    """needs_review documents the review agent has not seen yet (all tenants).

    For the `review --pending` operator command, never for an API route.
    """
    query = (
        select(Document.id)
        .where(Document.status == DocumentStatus.NEEDS_REVIEW)
        .where(Document.review.is_(None))
        .order_by(Document.created_at)
        .limit(limit)
    )
    return list(session.scalars(query))


# --- LLM cost ledger (ADR 0019) ---------------------------------------------


def add_llm_call(
    session: Session,
    *,
    tenant_id: uuid.UUID,
    document_id: uuid.UUID,
    purpose: str,
    model: str,
    usage: Usage,
    succeeded: bool,
) -> LlmCall:
    """Record one billed LLM job, with its cost at today's prices."""
    call = LlmCall(
        tenant_id=tenant_id,
        document_id=document_id,
        purpose=purpose,
        model=model,
        succeeded=succeeded,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_read_input_tokens=usage.cache_read_input_tokens,
        cache_creation_input_tokens=usage.cache_creation_input_tokens,
        cost_usd=cost_usd(model, usage),
    )
    session.add(call)
    return call


def _usage_columns():
    """The sums every usage report shows. SUM over no row is NULL: coalesce."""
    return (
        func.count().label("calls"),
        func.count().filter(LlmCall.cost_usd.is_(None)).label("unpriced_calls"),
        func.count(func.distinct(LlmCall.document_id)).label("documents"),
        func.coalesce(func.sum(LlmCall.input_tokens), 0).label("input_tokens"),
        func.coalesce(func.sum(LlmCall.output_tokens), 0).label("output_tokens"),
        func.coalesce(func.sum(LlmCall.cache_read_input_tokens), 0).label(
            "cache_read_input_tokens"
        ),
        func.coalesce(func.sum(LlmCall.cache_creation_input_tokens), 0).label(
            "cache_creation_input_tokens"
        ),
        func.coalesce(func.sum(LlmCall.cost_usd), 0).label("cost_usd"),
    )


def tenant_usage(
    session: Session, tenant_id: uuid.UUID, start: datetime, end: datetime
) -> list[Row]:
    """A tenant's LLM usage in [start, end), per purpose and model.

    The aggregation runs in Postgres (GROUP BY): only a few rows come back,
    however many calls there were.
    """
    query = (
        select(LlmCall.purpose, LlmCall.model, *_usage_columns())
        .where(
            LlmCall.tenant_id == tenant_id,
            LlmCall.created_at >= start,
            LlmCall.created_at < end,
        )
        .group_by(LlmCall.purpose, LlmCall.model)
        .order_by(LlmCall.purpose, LlmCall.model)
    )
    return list(session.execute(query))


def usage_by_tenant(session: Session, start: datetime, end: datetime) -> list[Row]:
    """Every tenant's LLM usage in [start, end), most expensive first.

    For the `usage` operator command, never for an API route (all tenants).
    """
    query = (
        select(Tenant.id, Tenant.name, *_usage_columns())
        .join(LlmCall, LlmCall.tenant_id == Tenant.id)
        .where(LlmCall.created_at >= start, LlmCall.created_at < end)
        .group_by(Tenant.id, Tenant.name)
        .order_by(func.sum(LlmCall.cost_usd).desc().nulls_last(), Tenant.name)
    )
    return list(session.execute(query))
