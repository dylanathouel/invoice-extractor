"""The processing job: extract one uploaded document and store the result.

Called by the queue worker (ADR 0009). It knows nothing about RabbitMQ: its
only contract with the worker is "return = done, raise = try again later".
"""

import logging
import uuid
from datetime import UTC, datetime

from opentelemetry import trace
from opentelemetry.trace import Span
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from invoice_extractor.db import repository
from invoice_extractor.db.models import LlmPurpose
from invoice_extractor.domain.models import DocumentStatus, ExtractedDocument
from invoice_extractor.domain.validation import ValidationIssue, validate_business
from invoice_extractor.extraction.base import ExtractionError, Extractor, Usage
from invoice_extractor.observability.logs import bind
from invoice_extractor.observability.tracing import record_error
from invoice_extractor.pricing import cost_usd
from invoice_extractor.review.agent import Reviewer, ReviewError
from invoice_extractor.review.decision import decide
from invoice_extractor.storage import FileStorage

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


def process_document(
    session_factory: sessionmaker[Session],
    storage: FileStorage,
    extractor: Extractor,
    document_id: uuid.UUID,
) -> DocumentStatus | None:
    """Run one extraction. Returns the final status, or None if there was nothing to do.

    Raises when another attempt may succeed (API down, rate limit, invalid
    JSON...): the worker then retries later (ADR 0010). The document stays
    `processing` meanwhile, and can be claimed again.
    """
    # Step 1: claim the document, atomically (ADR 0011). None = not found or
    # already finished: a duplicate message costs nothing.
    with session_factory.begin() as session:
        claim = repository.claim_document(session, document_id)
    if claim is None:
        logger.info("Document %s not found or already processed, skipped", document_id)
        return None
    bind(tenant_id=claim.tenant_id)  # in every later log line of this job

    # Step 2: the slow part (seconds), with NO open transaction: holding a
    # database connection while waiting for the LLM would exhaust the pool.
    # The span is the parent of the Anthropic SDK's own span for the call.
    with tracer.start_as_current_span(
        "extract_document",
        attributes={
            "app.document.id": str(document_id),
            "app.tenant.id": str(claim.tenant_id),
            "gen_ai.request.model": extractor.model,
        },
    ) as span:
        try:
            with storage.local_path(claim.storage_key) as path:
                extraction = extractor.extract(path)
        except ExtractionError as exc:
            # The model may have answered (and been billed) before failing.
            record_failed_call(
                session_factory, claim.tenant_id, document_id,
                LlmPurpose.EXTRACTION, exc,
            )  # fmt: skip
            if exc.retryable:
                raise  # recorded on the span by the `with` block
            # Permanent: same file, same failure. Record it, do not retry.
            record_error(span, exc)
            mark_failed(session_factory, document_id, str(exc))
            return DocumentStatus.FAILED
        # Any other exception propagates: temporary until proven otherwise.
        set_llm_attributes(span, extraction.model, extraction.usage)

    # Step 3: business validation (ADR 0001, level 2) and save the result.
    extracted = extraction.document
    issues = validate_business(extracted)
    status = DocumentStatus.NEEDS_REVIEW if issues else DocumentStatus.COMPLETED
    with session_factory.begin() as session:
        document = repository.get_document_for_processing(session, document_id)
        document.extracted_data = extracted.model_dump(mode="json")
        document.issues = [issue.model_dump(mode="json") for issue in issues]
        document.model = extraction.model  # the model that answered
        document.error_message = None
        document.status = status
        # Same transaction as the result: both are saved, or neither.
        repository.add_llm_call(
            session,
            tenant_id=claim.tenant_id,
            document_id=document_id,
            purpose=LlmPurpose.EXTRACTION,
            model=extraction.model,
            usage=extraction.usage,
            succeeded=True,
        )
    return status


def review_document(
    session_factory: sessionmaker[Session],
    storage: FileStorage,
    reviewer: Reviewer,
    document_id: uuid.UUID,
) -> DocumentStatus | None:
    """Run the review agent on a needs_review document (ADR 0015).

    Returns the new status, or None if there was nothing to review. Raises if
    the agent fails: the document simply stays needs_review for a human.
    """
    with session_factory() as session:
        document = repository.get_document_for_processing(session, document_id)
        if (
            document is None
            or document.status != DocumentStatus.NEEDS_REVIEW
            or document.review is not None
        ):
            return None
        storage_key = document.storage_key
        tenant_id = document.tenant_id
        extracted = ExtractedDocument.model_validate(document.extracted_data)
        issues = [ValidationIssue.model_validate(i) for i in document.issues or []]
    bind(tenant_id=tenant_id)

    # The agent loop takes several LLM calls: no transaction open meanwhile.
    try:
        with storage.local_path(storage_key) as path:
            outcome = reviewer.review(path, extracted, issues)
    except ReviewError as exc:
        record_failed_call(
            session_factory, tenant_id, document_id, LlmPurpose.REVIEW, exc
        )
        raise
    decision = decide(extracted, issues, outcome.answer, outcome.model)

    with session_factory.begin() as session:
        # Paid for even if another review wins the race below.
        repository.add_llm_call(
            session,
            tenant_id=tenant_id,
            document_id=document_id,
            purpose=LlmPurpose.REVIEW,
            model=outcome.model,
            usage=outcome.usage,
            succeeded=True,
        )
        # Locked re-check: if two reviews ran at once, only the first one writes.
        document = repository.get_document_for_processing(
            session, document_id, lock=True
        )
        if (
            document.status != DocumentStatus.NEEDS_REVIEW
            or document.review is not None
        ):
            return None
        document.review = decision.review.model_dump(mode="json")
        document.reviewed_at = datetime.now(UTC)
        document.extracted_data = decision.document.model_dump(mode="json")
        document.issues = [issue.model_dump(mode="json") for issue in decision.issues]
        document.status = decision.status
    logger.info(
        "Document %s reviewed: %s -> %s",
        document_id,
        outcome.answer.verdict,
        decision.status,
    )
    return decision.status


def extract_then_review(
    session_factory: sessionmaker[Session],
    storage: FileStorage,
    extractor: Extractor,
    reviewer: Reviewer | None,
    document_id: uuid.UUID,
) -> DocumentStatus | None:
    """The worker job: extraction, then the review agent if issues were found.

    The review is best effort. If it fails, the extraction is already saved
    and the document stays needs_review: a human reviews it, as without the
    agent. It is not retried through the queue (`review --pending` can run
    it again later).
    """
    status = process_document(session_factory, storage, extractor, document_id)
    if status != DocumentStatus.NEEDS_REVIEW or reviewer is None:
        return status
    try:
        return review_document(session_factory, storage, reviewer, document_id)
    except Exception:
        logger.exception("Review of %s failed: left for a human", document_id)
        return status


def record_failed_call(
    session_factory: sessionmaker[Session],
    tenant_id: uuid.UUID,
    document_id: uuid.UUID,
    purpose: LlmPurpose,
    error: ExtractionError | ReviewError,
) -> None:
    """Add a failed but billed call to the cost ledger (ADR 0019).

    Nothing to record if the model never answered (network error, 5xx: not
    billed). Never raises: losing one ledger row must not hide the real error.
    """
    usage = error.usage
    if usage is None or usage == Usage():
        return
    try:
        with session_factory.begin() as session:
            repository.add_llm_call(
                session,
                tenant_id=tenant_id,
                document_id=document_id,
                purpose=purpose,
                model=error.model or "unknown",
                usage=usage,
                succeeded=False,
            )
    except Exception:
        logger.exception("Could not record the cost of a failed %s call", purpose)


def set_llm_attributes(span: Span, model: str, usage: Usage) -> None:
    """What the call cost, on our span (the SDK's span has tokens, not dollars)."""
    span.set_attribute("gen_ai.response.model", model)
    cost = cost_usd(model, usage)
    if cost is not None:
        span.set_attribute("app.llm.cost_usd", float(cost))


def mark_failed(
    session_factory: sessionmaker[Session], document_id: uuid.UUID, message: str
) -> None:
    """Final failure, shown to the client. Also used by the worker when it gives up."""
    with session_factory.begin() as session:
        document = repository.get_document_for_processing(session, document_id)
        if document is not None:
            document.status = DocumentStatus.FAILED
            document.error_message = message


def reset_for_replay(
    session_factory: sessionmaker[Session], document_id: uuid.UUID
) -> bool:
    """Put a dead-lettered document back to `pending`. False if it must not run again."""
    try:
        with session_factory.begin() as session:
            document = repository.get_document_for_processing(session, document_id)
            if document is None or document.status not in (
                DocumentStatus.FAILED,
                DocumentStatus.PROCESSING,  # dead-lettered after worker crashes
            ):
                return False
            document.status = DocumentStatus.PENDING
            document.error_message = None
    except IntegrityError:
        # The client uploaded the same file again after the failure: the new
        # document is active, the unique index refuses a second one (ADR 0011).
        logger.info("Document %s was uploaded again since, not replayed", document_id)
        return False
    return True
