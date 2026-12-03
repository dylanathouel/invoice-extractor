"""Tests for the processing job, with a real database and a fake LLM."""

import uuid

import pytest

from invoice_extractor.db import repository
from invoice_extractor.domain.models import DocumentStatus
from invoice_extractor.extraction.base import ExtractionError
from invoice_extractor.processing import process_document


@pytest.fixture
def document_id(session_factory, storage) -> uuid.UUID:
    """A pending document, with its file in storage."""
    document_id = uuid.uuid4()
    with session_factory.begin() as session:
        tenant, _ = repository.create_tenant(session, "Acme")
        key = f"{tenant.id}/{document_id}.png"
        storage.save(key, b"fake png")
        repository.add_document(
            session,
            document_id=document_id,
            tenant_id=tenant.id,
            filename="invoice.png",
            content_type="image/png",
            size_bytes=8,
            sha256="a" * 64,
            storage_key=key,
        )
    return document_id


def run(session_factory, storage, extractor, document_id):
    process_document(session_factory, storage, extractor, document_id)
    with session_factory() as session:
        return repository.get_document_for_processing(session, document_id)


def test_clean_document_is_completed(
    session_factory, storage, fake_extractor, document_id
):
    document = run(session_factory, storage, fake_extractor, document_id)

    assert document.status == DocumentStatus.COMPLETED
    assert document.extracted_data["total"] == "14160.00"  # Decimal kept as a string
    assert document.issues == []
    assert document.model == "fake-model"
    assert len(fake_extractor.calls) == 1


def test_document_with_business_issues_needs_review(
    session_factory, storage, fake_extractor, document_id, extracted_document
):
    fake_extractor.result = extracted_document.model_copy(
        update={"allocation_number": None}
    )

    document = run(session_factory, storage, fake_extractor, document_id)

    assert document.status == DocumentStatus.NEEDS_REVIEW
    assert [issue["code"] for issue in document.issues] == ["missing_allocation_number"]
    assert document.extracted_data is not None


def test_extraction_error_marks_the_document_failed(
    session_factory, storage, fake_extractor, document_id
):
    fake_extractor.error = ExtractionError("The model refused")

    document = run(session_factory, storage, fake_extractor, document_id)

    assert document.status == DocumentStatus.FAILED
    assert document.error_message == "The model refused"
    assert document.extracted_data is None


def test_unexpected_error_does_not_leave_the_document_processing(
    session_factory, storage, fake_extractor, document_id
):
    fake_extractor.error = ConnectionError("secret internal detail")

    document = run(session_factory, storage, fake_extractor, document_id)

    assert document.status == DocumentStatus.FAILED
    assert "secret" not in document.error_message  # internals stay in the logs


def test_already_processed_document_is_not_extracted_again(
    session_factory, storage, fake_extractor, document_id
):
    run(session_factory, storage, fake_extractor, document_id)
    run(session_factory, storage, fake_extractor, document_id)

    assert len(fake_extractor.calls) == 1  # one LLM call, not two


def test_unknown_document_is_ignored(session_factory, storage, fake_extractor):
    process_document(session_factory, storage, fake_extractor, uuid.uuid4())

    assert fake_extractor.calls == []
