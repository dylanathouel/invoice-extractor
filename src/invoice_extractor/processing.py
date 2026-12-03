"""The processing job: extract one uploaded document and store the result.

Called by the queue worker (ADR 0009). It knows nothing about RabbitMQ: its
only contract with the worker is "return = done, raise = try again later".
"""

import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from invoice_extractor.db import repository
from invoice_extractor.domain.models import DocumentStatus, ExtractedDocument
from invoice_extractor.domain.validation import ValidationIssue, validate_business
from invoice_extractor.extraction.base import ExtractionError, Extractor
from invoice_extractor.review.agent import Reviewer
from invoice_extractor.review.decision import decide
from invoice_extractor.storage import FileStorage

logger = logging.getLogger(__name__)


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
        storage_key = repository.claim_document(session, document_id)
    if storage_key is None:
        logger.info("Document %s not found or already processed, skipped", document_id)
        return None

    # Step 2: the slow part (seconds), with NO open transaction: holding a
    # database connection while waiting for the LLM would exhaust the pool.
    try:
        with storage.local_path(storage_key) as path:
            extraction = extractor.extract(path)
    except ExtractionError as exc:
        if exc.retryable:
            raise
        # Permanent: same file, same failure. Record it, do not retry.
        mark_failed(session_factory, document_id, str(exc))
        return DocumentStatus.FAILED
    # Any other exception propagates: temporary until proven otherwise.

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
        extracted = ExtractedDocument.model_validate(document.extracted_data)
        issues = [ValidationIssue.model_validate(i) for i in document.issues or []]

    # The agent loop takes several LLM calls: no transaction open meanwhile.
    with storage.local_path(storage_key) as path:
        outcome = reviewer.review(path, extracted, issues)
    decision = decide(extracted, issues, outcome.answer, outcome.model)

    with session_factory.begin() as session:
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
