"""Tests for the processing job, with a real database and a fake LLM.

Contract with the worker: return = done (ack), raise = retry later.
"""

import uuid

import pytest

from invoice_extractor.db import repository
from invoice_extractor.domain.models import DocumentStatus
from invoice_extractor.extraction.base import ExtractionError, InvalidOutputError
from invoice_extractor.processing import (
    mark_failed,
    process_document,
    reset_for_replay,
)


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


def load(session_factory, document_id):
    with session_factory() as session:
        return repository.get_document_for_processing(session, document_id)


def set_status(session_factory, document_id, status):
    with session_factory.begin() as session:
        repository.get_document_for_processing(session, document_id).status = status


# --- Results that end the job (the worker acks) ------------------------------


def test_clean_document_is_completed(
    session_factory, storage, fake_extractor, document_id
):
    status = process_document(session_factory, storage, fake_extractor, document_id)

    document = load(session_factory, document_id)
    assert status == document.status == DocumentStatus.COMPLETED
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

    status = process_document(session_factory, storage, fake_extractor, document_id)

    document = load(session_factory, document_id)
    assert status == DocumentStatus.NEEDS_REVIEW
    assert [issue["code"] for issue in document.issues] == ["missing_allocation_number"]


def test_permanent_extraction_error_fails_at_once(
    session_factory, storage, fake_extractor, document_id
):
    fake_extractor.error = ExtractionError("The model refused")

    status = process_document(session_factory, storage, fake_extractor, document_id)

    document = load(session_factory, document_id)
    assert status == document.status == DocumentStatus.FAILED
    assert document.error_message == "The model refused"
    assert document.extracted_data is None


# --- Errors worth another attempt (the worker retries) -----------------------


@pytest.mark.parametrize(
    "error",
    [
        InvalidOutputError("bad JSON"),  # ADR 0001: schema failure = retry
        ConnectionError("API unreachable"),  # anything unknown = temporary
    ],
)
def test_temporary_error_is_raised_for_the_worker(
    session_factory, storage, fake_extractor, document_id, error
):
    fake_extractor.error = error

    with pytest.raises(type(error)):
        process_document(session_factory, storage, fake_extractor, document_id)

    # Still claimable by the next attempt; nothing shown as failed yet.
    assert load(session_factory, document_id).status == DocumentStatus.PROCESSING


def test_next_attempt_succeeds_after_a_temporary_error(
    session_factory, storage, fake_extractor, document_id
):
    fake_extractor.error = ConnectionError("API unreachable")
    with pytest.raises(ConnectionError):
        process_document(session_factory, storage, fake_extractor, document_id)

    fake_extractor.error = None
    status = process_document(session_factory, storage, fake_extractor, document_id)

    assert status == DocumentStatus.COMPLETED


# --- Idempotency (ADR 0011) --------------------------------------------------


def test_finished_document_is_not_extracted_again(
    session_factory, storage, fake_extractor, document_id
):
    """A duplicate message (redelivery, replay) does not cost a second LLM call."""
    process_document(session_factory, storage, fake_extractor, document_id)

    second = process_document(session_factory, storage, fake_extractor, document_id)

    assert second is None
    assert len(fake_extractor.calls) == 1


def test_document_left_processing_by_a_crash_is_taken_over(
    session_factory, storage, fake_extractor, document_id
):
    set_status(session_factory, document_id, DocumentStatus.PROCESSING)

    status = process_document(session_factory, storage, fake_extractor, document_id)

    assert status == DocumentStatus.COMPLETED


def test_unknown_document_is_ignored(session_factory, storage, fake_extractor):
    assert (
        process_document(session_factory, storage, fake_extractor, uuid.uuid4()) is None
    )
    assert fake_extractor.calls == []


# --- Helpers used by the worker and the replay -------------------------------


def test_mark_failed(session_factory, document_id):
    mark_failed(session_factory, document_id, "Extraction failed after 4 attempts")

    document = load(session_factory, document_id)
    assert document.status == DocumentStatus.FAILED
    assert document.error_message == "Extraction failed after 4 attempts"


@pytest.mark.parametrize("status", [DocumentStatus.FAILED, DocumentStatus.PROCESSING])
def test_dead_lettered_document_is_reset_for_replay(
    session_factory, document_id, status
):
    set_status(session_factory, document_id, status)

    assert reset_for_replay(session_factory, document_id) is True

    document = load(session_factory, document_id)
    assert document.status == DocumentStatus.PENDING
    assert document.error_message is None


def test_finished_document_is_not_replayed(session_factory, document_id):
    set_status(session_factory, document_id, DocumentStatus.COMPLETED)

    assert reset_for_replay(session_factory, document_id) is False
    assert load(session_factory, document_id).status == DocumentStatus.COMPLETED


def test_document_uploaded_again_is_not_replayed(session_factory, document_id):
    """The client re-uploaded the file after the failure: the new copy wins."""
    mark_failed(session_factory, document_id, "Queue down")
    with session_factory.begin() as session:
        old = repository.get_document_for_processing(session, document_id)
        repository.add_document(
            session,
            document_id=uuid.uuid4(),
            tenant_id=old.tenant_id,
            filename="invoice.png",
            content_type="image/png",
            size_bytes=8,
            sha256=old.sha256,  # same content
            storage_key="other",
        )

    assert reset_for_replay(session_factory, document_id) is False
    assert load(session_factory, document_id).status == DocumentStatus.FAILED
