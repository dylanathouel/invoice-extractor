"""Tests for the processing job, with a real database and a fake LLM.

Contract with the worker: return = done (ack), raise = retry later.
"""

import uuid
from decimal import Decimal

import pytest
from opentelemetry.trace import StatusCode
from sqlalchemy import select

from invoice_extractor.db import repository
from invoice_extractor.db.models import LlmCall
from invoice_extractor.domain.models import DocumentStatus
from invoice_extractor.extraction.base import (
    ExtractionError,
    InvalidOutputError,
    Usage,
)
from invoice_extractor.processing import (
    extract_then_review,
    mark_failed,
    process_document,
    reset_for_replay,
    review_document,
)
from invoice_extractor.review.agent import ReviewError, ReviewOutcome
from invoice_extractor.review.models import Correction, ReviewAnswer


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


# --- Review agent (ADR 0015) -------------------------------------------------


@pytest.fixture
def needs_review_id(
    session_factory, storage, fake_extractor, document_id, extracted_document
):
    """A document whose extraction misread the VAT amount: needs_review."""
    fake_extractor.result = extracted_document.model_copy(
        update={"vat_amount": Decimal("2180.00")}
    )
    status = process_document(session_factory, storage, fake_extractor, document_id)
    assert status == DocumentStatus.NEEDS_REVIEW
    return document_id


def fix_vat(fake_reviewer):
    fake_reviewer.answer = ReviewAnswer(
        verdict="corrected",
        summary="The VAT amount was misread.",
        findings=[],
        corrections=[
            Correction(field="vat_amount", value="2160.00", evidence="2,160.00")
        ],
    )


def test_review_that_fixes_the_extraction_completes_the_document(
    session_factory, storage, fake_reviewer, needs_review_id
):
    fix_vat(fake_reviewer)

    status = review_document(session_factory, storage, fake_reviewer, needs_review_id)

    document = load(session_factory, needs_review_id)
    assert status == document.status == DocumentStatus.COMPLETED
    assert document.extracted_data["vat_amount"] == "2160.00"
    assert document.issues == []
    assert document.review["applied"][0]["before"] == "2180.00"
    assert document.review["model"] == "fake-reviewer"
    assert document.reviewed_at is not None


def test_review_that_confirms_the_problem_keeps_it_for_a_human(
    session_factory, storage, fake_reviewer, needs_review_id
):
    status = review_document(session_factory, storage, fake_reviewer, needs_review_id)

    document = load(session_factory, needs_review_id)
    assert status == document.status == DocumentStatus.NEEDS_REVIEW
    assert document.extracted_data["vat_amount"] == "2180.00"
    assert document.review["verdict"] == "confirmed_problem"
    assert len(document.review["issues_before"]) == len(document.issues)


def test_document_is_reviewed_only_once(
    session_factory, storage, fake_reviewer, needs_review_id
):
    review_document(session_factory, storage, fake_reviewer, needs_review_id)

    again = review_document(session_factory, storage, fake_reviewer, needs_review_id)

    assert again is None
    assert len(fake_reviewer.calls) == 1


def test_clean_or_unknown_document_is_not_reviewed(
    session_factory, storage, fake_extractor, fake_reviewer, document_id
):
    process_document(session_factory, storage, fake_extractor, document_id)

    assert review_document(session_factory, storage, fake_reviewer, document_id) is None
    assert (
        review_document(session_factory, storage, fake_reviewer, uuid.uuid4()) is None
    )
    assert fake_reviewer.calls == []


def test_concurrent_review_does_not_overwrite_the_first(
    session_factory, storage, fake_reviewer, needs_review_id
):
    """Another review saved its answer while this one was calling the LLM."""

    def other_review_wins(path, extracted, issues):
        with session_factory.begin() as session:
            document = repository.get_document_for_processing(session, needs_review_id)
            document.review = {"verdict": "unsure"}
        return ReviewOutcome(fake_reviewer.answer, "fake", 1, Usage())

    fake_reviewer.review = other_review_wins

    assert (
        review_document(session_factory, storage, fake_reviewer, needs_review_id)
        is None
    )
    assert load(session_factory, needs_review_id).review == {"verdict": "unsure"}


def test_extract_then_review_runs_the_agent_on_issues(
    session_factory,
    storage,
    fake_extractor,
    fake_reviewer,
    document_id,
    extracted_document,
):
    fake_extractor.result = extracted_document.model_copy(
        update={"vat_amount": Decimal("2180.00")}
    )
    fix_vat(fake_reviewer)

    status = extract_then_review(
        session_factory, storage, fake_extractor, fake_reviewer, document_id
    )

    assert status == DocumentStatus.COMPLETED


def test_extract_then_review_skips_the_agent_when_clean_or_disabled(
    session_factory, storage, fake_extractor, fake_reviewer, document_id
):
    status = extract_then_review(
        session_factory, storage, fake_extractor, fake_reviewer, document_id
    )

    assert status == DocumentStatus.COMPLETED
    assert fake_reviewer.calls == []


def test_failed_review_leaves_the_document_for_a_human(
    session_factory,
    storage,
    fake_extractor,
    fake_reviewer,
    document_id,
    extracted_document,
):
    fake_extractor.result = extracted_document.model_copy(update={"total": Decimal(1)})
    fake_reviewer.error = ReviewError("No answer after 8 turns")

    status = extract_then_review(
        session_factory, storage, fake_extractor, fake_reviewer, document_id
    )

    assert status == DocumentStatus.NEEDS_REVIEW
    document = load(session_factory, document_id)
    assert document.status == DocumentStatus.NEEDS_REVIEW
    assert document.review is None  # `review --pending` can try again


def test_without_a_reviewer_needs_review_stays(
    session_factory, storage, fake_extractor, document_id, extracted_document
):
    fake_extractor.result = extracted_document.model_copy(update={"total": Decimal(1)})

    status = extract_then_review(
        session_factory, storage, fake_extractor, None, document_id
    )

    assert status == DocumentStatus.NEEDS_REVIEW


def test_list_unreviewed(session_factory, storage, fake_reviewer, needs_review_id):
    with session_factory() as session:
        assert needs_review_id in repository.list_unreviewed(session)

    review_document(session_factory, storage, fake_reviewer, needs_review_id)

    with session_factory() as session:
        assert needs_review_id not in repository.list_unreviewed(session)


# --- Cost ledger and spans (ADR 0018, 0019) -------------------------------------

HAIKU_CALL = Usage(input_tokens=2000, output_tokens=500)  # $0.00045


def ledger(session_factory, document_id) -> list[LlmCall]:
    with session_factory() as session:
        query = select(LlmCall).where(LlmCall.document_id == document_id)
        # Not by created_at: inside one test transaction, now() never moves.
        return list(session.scalars(query.order_by(LlmCall.purpose)))


def test_an_extraction_is_recorded_in_the_ledger_with_its_cost(
    session_factory, storage, fake_extractor, document_id
):
    fake_extractor.model = "claude-haiku-5-5"
    fake_extractor.usage = HAIKU_CALL

    process_document(session_factory, storage, fake_extractor, document_id)

    [call] = ledger(session_factory, document_id)
    assert call.tenant_id == load(session_factory, document_id).tenant_id
    assert (call.purpose, call.model, call.succeeded) == (
        "extraction",
        "claude-haiku-5-5",
        True,
    )
    assert (call.input_tokens, call.output_tokens) == (2000, 500)
    assert call.cost_usd == Decimal("0.000450")


def test_a_billed_answer_that_failed_is_recorded_too(
    session_factory, storage, fake_extractor, document_id
):
    error = InvalidOutputError("bad JSON")
    error.usage, error.model = HAIKU_CALL, "claude-haiku-5-5"
    fake_extractor.error = error

    with pytest.raises(InvalidOutputError):  # still retried by the worker
        process_document(session_factory, storage, fake_extractor, document_id)

    [call] = ledger(session_factory, document_id)
    assert (call.succeeded, call.cost_usd) == (False, Decimal("0.000450"))


def test_an_error_before_any_answer_costs_nothing(
    session_factory, storage, fake_extractor, document_id
):
    fake_extractor.error = ExtractionError("The model API rejected the document")

    process_document(session_factory, storage, fake_extractor, document_id)

    assert ledger(session_factory, document_id) == []


def test_a_ledger_failure_does_not_hide_the_real_error(
    session_factory, storage, fake_extractor, document_id, monkeypatch, caplog
):
    error = InvalidOutputError("bad JSON")
    error.usage, error.model = HAIKU_CALL, "claude-haiku-5-5"
    fake_extractor.error = error

    def broken(*args, **kwargs):
        raise RuntimeError("database down")

    monkeypatch.setattr(repository, "add_llm_call", broken)

    with pytest.raises(InvalidOutputError):
        process_document(session_factory, storage, fake_extractor, document_id)
    assert "Could not record the cost" in caplog.text


def test_the_extraction_span_has_the_model_and_the_cost(
    session_factory, storage, fake_extractor, document_id, spans
):
    fake_extractor.model = "claude-haiku-5-5"
    fake_extractor.usage = HAIKU_CALL

    process_document(session_factory, storage, fake_extractor, document_id)

    [span] = [s for s in spans.get_finished_spans() if s.name == "extract_document"]
    assert span.attributes["app.document.id"] == str(document_id)
    assert span.attributes["gen_ai.response.model"] == "claude-haiku-5-5"
    assert span.attributes["app.llm.cost_usd"] == pytest.approx(0.00045)


def test_a_permanent_failure_marks_the_span_failed(
    session_factory, storage, fake_extractor, document_id, spans
):
    fake_extractor.error = ExtractionError("The model refused")

    process_document(session_factory, storage, fake_extractor, document_id)

    [span] = [s for s in spans.get_finished_spans() if s.name == "extract_document"]
    assert span.status.status_code == StatusCode.ERROR


def test_a_review_is_recorded_in_the_ledger(
    session_factory, storage, fake_reviewer, needs_review_id
):
    fake_reviewer.model = "claude-haiku-5-5"
    fake_reviewer.usage = HAIKU_CALL

    review_document(session_factory, storage, fake_reviewer, needs_review_id)

    _, review = ledger(session_factory, needs_review_id)  # extraction, review
    assert (review.purpose, review.succeeded) == ("review", True)
    assert review.cost_usd == Decimal("0.000450")


def test_a_failed_review_records_the_turns_it_paid_for(
    session_factory, storage, fake_reviewer, needs_review_id
):
    fake_reviewer.error = ReviewError(
        "No answer after 8 turns", HAIKU_CALL, "claude-haiku-5-5"
    )

    with pytest.raises(ReviewError):
        review_document(session_factory, storage, fake_reviewer, needs_review_id)

    _, review = ledger(session_factory, needs_review_id)
    assert (review.purpose, review.succeeded) == ("review", False)
