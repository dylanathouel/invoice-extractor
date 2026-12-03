"""The extraction contract shared by every LLM provider (ADR 0005)."""

from pathlib import Path
from typing import Protocol

from invoice_extractor.domain.models import ExtractedDocument

# Supported file extension -> media type. Shared by the API (upload check)
# and the extractors (content block type).
MEDIA_TYPES = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


class ExtractionError(Exception):
    """The document could not be turned into an ExtractedDocument.

    By default the failure is permanent: trying again with the same file
    gives the same result (the model refused, the file is unreadable...),
    so the document is marked failed at once (ADR 0010).
    A document with business problems is NOT an ExtractionError: it is a
    valid ExtractedDocument whose issues come from validate_business.
    """

    retryable = False


class InvalidOutputError(ExtractionError):
    """The model answered, but its JSON does not match the schema.

    A system failure (ADR 0001, level 1): the model samples its answer, so a
    new attempt may succeed. The queue worker retries it (ADR 0010).
    """

    retryable = True


class Extractor(Protocol):
    """Anything that can turn a document file into an ExtractedDocument."""

    # Which model produced the result: stored with each document, and needed
    # to compare models in phase 4.
    model: str

    def extract(self, path: Path) -> ExtractedDocument: ...
