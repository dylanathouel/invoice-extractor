"""Tests for the data access layer, against a real Postgres (see conftest)."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from invoice_extractor.db import repository
from invoice_extractor.db.models import Document, LlmPurpose
from invoice_extractor.domain.models import DocumentStatus
from invoice_extractor.extraction.base import Usage


def new_document(session, tenant_id, filename="invoice.pdf", sha256=None) -> Document:
    return repository.add_document(
        session,
        document_id=uuid.uuid4(),
        tenant_id=tenant_id,
        filename=filename,
        content_type="application/pdf",
        size_bytes=123,
        sha256=sha256 or uuid.uuid4().hex * 2,  # 64 hex chars, unique content
        storage_key=f"{tenant_id}/{filename}",
    )


# --- Tenants and API keys ----------------------------------------------------


def test_api_key_is_stored_hashed(db_session):
    tenant, api_key = repository.create_tenant(db_session, "Acme")

    assert tenant.api_key_hash != api_key
    assert tenant.api_key_hash == repository.hash_api_key(api_key)


def test_tenant_is_found_by_its_api_key(db_session):
    tenant, api_key = repository.create_tenant(db_session, "Acme")

    assert repository.get_tenant_by_api_key(db_session, api_key) == tenant
    assert repository.get_tenant_by_api_key(db_session, "wrong-key") is None


def test_tenant_names_are_unique(db_session):
    repository.create_tenant(db_session, "Acme")

    with pytest.raises(IntegrityError):
        repository.create_tenant(db_session, "Acme")


# --- Documents ---------------------------------------------------------------


def test_new_document_is_pending(db_session):
    tenant, _ = repository.create_tenant(db_session, "Acme")

    document = new_document(db_session, tenant.id)

    assert document.status == DocumentStatus.PENDING
    assert document.created_at is not None
    assert document.created_at.tzinfo is not None  # timestamptz


def test_document_of_another_tenant_is_not_found(db_session):
    """Tenant isolation (ADR 0007): another tenant's document does not exist."""
    acme, _ = repository.create_tenant(db_session, "Acme")
    beta, _ = repository.create_tenant(db_session, "Beta")
    document = new_document(db_session, acme.id)

    assert repository.get_document(db_session, acme.id, document.id) == document
    assert repository.get_document(db_session, beta.id, document.id) is None


def test_list_returns_only_the_tenant_documents_newest_first(db_session):
    acme, _ = repository.create_tenant(db_session, "Acme")
    beta, _ = repository.create_tenant(db_session, "Beta")
    first = new_document(db_session, acme.id, "first.pdf")
    # now() is the transaction start time, identical for every row in a test:
    # set created_at explicitly to make the order observable.
    db_session.execute(
        text(
            "UPDATE documents SET created_at = now() - interval '1 hour' WHERE id = :id"
        ),
        {"id": first.id},
    )
    second = new_document(db_session, acme.id, "second.pdf")
    new_document(db_session, beta.id, "other-tenant.pdf")
    db_session.expire_all()

    documents = repository.list_documents(db_session, acme.id, limit=10, offset=0)

    assert [d.id for d in documents] == [second.id, first.id]


def test_list_is_paginated(db_session):
    acme, _ = repository.create_tenant(db_session, "Acme")
    for i in range(3):
        new_document(db_session, acme.id, f"{i}.pdf")

    page1 = repository.list_documents(db_session, acme.id, limit=2, offset=0)
    page2 = repository.list_documents(db_session, acme.id, limit=2, offset=2)

    assert len(page1) == 2
    assert len(page2) == 1
    assert {d.id for d in page1}.isdisjoint({d.id for d in page2})


def test_extraction_result_round_trips_as_jsonb(db_session, valid_payload):
    acme, _ = repository.create_tenant(db_session, "Acme")
    document = new_document(db_session, acme.id)

    document.extracted_data = valid_payload
    document.issues = [{"code": "total_mismatch", "field": "total", "message": "x"}]
    db_session.flush()
    db_session.expire_all()  # force a reload from the database

    reloaded = repository.get_document(db_session, acme.id, document.id)
    assert reloaded.extracted_data == valid_payload
    assert reloaded.issues[0]["code"] == "total_mismatch"


def test_database_rejects_an_unknown_status(db_session):
    """The CHECK constraint protects the data even from code that bypasses the ORM."""
    acme, _ = repository.create_tenant(db_session, "Acme")
    document = new_document(db_session, acme.id)

    with pytest.raises(IntegrityError):
        db_session.execute(
            text("UPDATE documents SET status = 'lost' WHERE id = :id"),
            {"id": document.id},
        )


# --- Idempotency (ADR 0011) --------------------------------------------------


def test_same_content_twice_is_refused_by_the_database(db_session):
    acme, _ = repository.create_tenant(db_session, "Acme")
    new_document(db_session, acme.id, sha256="b" * 64)

    with pytest.raises(IntegrityError):
        new_document(db_session, acme.id, sha256="b" * 64)


def test_same_content_is_allowed_again_after_a_failure(db_session):
    acme, _ = repository.create_tenant(db_session, "Acme")
    first = new_document(db_session, acme.id, sha256="b" * 64)
    first.status = DocumentStatus.FAILED
    db_session.flush()

    second = new_document(db_session, acme.id, sha256="b" * 64)

    assert repository.find_active_duplicate(db_session, acme.id, "b" * 64) == second


def test_two_tenants_can_upload_the_same_content(db_session):
    acme, _ = repository.create_tenant(db_session, "Acme")
    beta, _ = repository.create_tenant(db_session, "Beta")
    new_document(db_session, acme.id, sha256="b" * 64)

    new_document(db_session, beta.id, sha256="b" * 64)  # no error

    assert repository.find_active_duplicate(db_session, beta.id, "c" * 64) is None


@pytest.mark.parametrize("status", [DocumentStatus.PENDING, DocumentStatus.PROCESSING])
def test_unfinished_document_can_be_claimed(db_session, status):
    acme, _ = repository.create_tenant(db_session, "Acme")
    document = new_document(db_session, acme.id)
    document.status = status
    db_session.flush()

    claim = repository.claim_document(db_session, document.id)

    assert claim == (document.storage_key, acme.id)
    db_session.refresh(document)
    assert document.status == DocumentStatus.PROCESSING


@pytest.mark.parametrize(
    "status",
    [DocumentStatus.COMPLETED, DocumentStatus.NEEDS_REVIEW, DocumentStatus.FAILED],
)
def test_finished_document_cannot_be_claimed(db_session, status):
    acme, _ = repository.create_tenant(db_session, "Acme")
    document = new_document(db_session, acme.id)
    document.status = status
    db_session.flush()

    assert repository.claim_document(db_session, document.id) is None
    db_session.refresh(document)
    assert document.status == status


def test_unknown_document_cannot_be_claimed(db_session):
    assert repository.claim_document(db_session, uuid.uuid4()) is None


# --- LLM cost ledger -----------------------------------------------------------

DECEMBER = (datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC))
# 1M input tokens of Opus 5.5 = $4, 100K output tokens = $2.
OPUS_CALL = Usage(input_tokens=1_000_000, output_tokens=100_000)


def add_call(session, document, *, model="claude-opus-5-5", usage=OPUS_CALL,
             purpose=LlmPurpose.EXTRACTION, succeeded=True, day=15):  # fmt: skip
    call = repository.add_llm_call(
        session,
        tenant_id=document.tenant_id,
        document_id=document.id,
        purpose=purpose,
        model=model,
        usage=usage,
        succeeded=succeeded,
    )
    call.created_at = datetime(2026, 12, day, 12, tzinfo=UTC)
    session.flush()
    return call


def test_a_call_is_recorded_with_its_cost(db_session):
    acme, _ = repository.create_tenant(db_session, "Acme")
    call = add_call(db_session, new_document(db_session, acme.id))

    assert call.cost_usd == Decimal("6.000000")


def test_an_unknown_model_has_an_unknown_cost_not_zero(db_session):
    acme, _ = repository.create_tenant(db_session, "Acme")
    call = add_call(db_session, new_document(db_session, acme.id), model="mystery")

    assert call.cost_usd is None


def test_tenant_usage_sums_per_purpose_and_model(db_session):
    acme, _ = repository.create_tenant(db_session, "Acme")
    beta, _ = repository.create_tenant(db_session, "Beta")
    first = new_document(db_session, acme.id)
    second = new_document(db_session, acme.id)
    add_call(db_session, first)
    add_call(db_session, first, succeeded=False)  # failed, but billed
    add_call(db_session, second)
    add_call(db_session, second, purpose=LlmPurpose.REVIEW, model="mystery")
    add_call(db_session, first, day=31)  # still December
    add_call(db_session, new_document(db_session, beta.id))  # another tenant

    rows = repository.tenant_usage(db_session, acme.id, *DECEMBER)

    extraction, review = rows
    assert (extraction.purpose, extraction.model) == ("extraction", "claude-opus-5-5")
    assert extraction.calls == 4
    assert extraction.documents == 2
    assert extraction.input_tokens == 4_000_000
    assert extraction.cost_usd == Decimal("24.000000")
    assert (review.purpose, review.calls, review.unpriced_calls) == ("review", 1, 1)
    assert review.cost_usd == 0  # unknown price: counted in unpriced_calls


def test_tenant_usage_only_counts_the_period(db_session):
    acme, _ = repository.create_tenant(db_session, "Acme")
    call = add_call(db_session, new_document(db_session, acme.id))
    call.created_at = datetime(2027, 1, 1, tzinfo=UTC)  # end is excluded
    db_session.flush()

    assert repository.tenant_usage(db_session, acme.id, *DECEMBER) == []


def test_usage_by_tenant_lists_the_most_expensive_first(db_session):
    acme, _ = repository.create_tenant(db_session, "Acme")
    beta, _ = repository.create_tenant(db_session, "Beta")
    repository.create_tenant(db_session, "Idle")  # no call: not listed
    add_call(db_session, new_document(db_session, acme.id))
    beta_document = new_document(db_session, beta.id)
    add_call(db_session, beta_document)
    add_call(db_session, beta_document, purpose=LlmPurpose.REVIEW)

    rows = repository.usage_by_tenant(db_session, *DECEMBER)

    assert [(row.name, row.calls, row.cost_usd) for row in rows] == [
        ("Beta", 2, Decimal("12.000000")),
        ("Acme", 1, Decimal("6.000000")),
    ]
