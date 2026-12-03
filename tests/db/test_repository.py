"""Tests for the data access layer, against a real Postgres (see conftest)."""

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from invoice_extractor.db import repository
from invoice_extractor.db.models import Document
from invoice_extractor.domain.models import DocumentStatus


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

    assert repository.claim_document(db_session, document.id) == document.storage_key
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
