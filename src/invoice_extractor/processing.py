"""The processing job: extract one uploaded document and store the result.

Phase 1: run by FastAPI BackgroundTasks, in the API process (ADR 0008).
Phase 2: the same function will be called by a RabbitMQ worker.
"""

import logging
import uuid

from sqlalchemy.orm import Session, sessionmaker

from invoice_extractor.db import repository
from invoice_extractor.domain.models import DocumentStatus
from invoice_extractor.domain.validation import validate_business
from invoice_extractor.extraction.base import ExtractionError, Extractor
from invoice_extractor.storage import FileStorage

logger = logging.getLogger(__name__)


def process_document(
    session_factory: sessionmaker[Session],
    storage: FileStorage,
    extractor: Extractor,
    document_id: uuid.UUID,
) -> None:
    # Step 1: claim the document (pending -> processing), in a short transaction.
    with session_factory.begin() as session:
        document = repository.get_document_for_processing(session, document_id)
        if document is None:
            logger.warning("Document %s not found, nothing to process", document_id)
            return
        if document.status != DocumentStatus.PENDING:
            # Already processed or being processed: do not pay for a second
            # LLM call. Real idempotency (concurrent workers) comes in phase 2.
            logger.info("Document %s is %s, skipped", document_id, document.status)
            return
        document.status = DocumentStatus.PROCESSING
        storage_key = document.storage_key

    # Step 2: the slow part (seconds), with NO open transaction: holding a
    # database connection while waiting for the LLM would exhaust the pool.
    try:
        with storage.local_path(storage_key) as path:
            extracted = extractor.extract(path)
    except ExtractionError as exc:
        _mark_failed(session_factory, document_id, str(exc))
        return
    except Exception:
        # Anything else (API down, file missing, bug): the document must not
        # stay stuck in "processing". Details go to the logs, not to the client.
        logger.exception("Unexpected error while processing document %s", document_id)
        _mark_failed(session_factory, document_id, "Unexpected error during extraction")
        return

    # Step 3: business validation (ADR 0001, level 2) and save the result.
    issues = validate_business(extracted)
    with session_factory.begin() as session:
        document = repository.get_document_for_processing(session, document_id)
        document.extracted_data = extracted.model_dump(mode="json")
        document.issues = [issue.model_dump(mode="json") for issue in issues]
        document.model = extractor.model
        document.status = (
            DocumentStatus.NEEDS_REVIEW if issues else DocumentStatus.COMPLETED
        )


def _mark_failed(
    session_factory: sessionmaker[Session], document_id: uuid.UUID, message: str
) -> None:
    with session_factory.begin() as session:
        document = repository.get_document_for_processing(session, document_id)
        document.status = DocumentStatus.FAILED
        document.error_message = message
