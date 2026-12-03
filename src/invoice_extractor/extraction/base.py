"""The extraction contract shared by every LLM provider (ADR 0005)."""

from dataclasses import dataclass, field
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

    `usage` and `model` are set when the model DID answer (and was billed)
    but the answer was unusable: the cost ledger records it (ADR 0019).
    """

    retryable = False
    usage: "Usage | None" = None
    model: str | None = None


class InvalidOutputError(ExtractionError):
    """The model answered, but its JSON does not match the schema.

    A system failure (ADR 0001, level 1): the model samples its answer, so a
    new attempt may succeed. The queue worker retries it (ADR 0010).
    """

    retryable = True


@dataclass(frozen=True)
class Usage:
    """Tokens billed for one extraction: what the cost is computed from."""

    input_tokens: int = 0
    output_tokens: int = 0  # includes thinking tokens
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0

    def __add__(self, other: "Usage") -> "Usage":
        """Sum of two calls: an agent loop makes several."""
        return Usage(
            self.input_tokens + other.input_tokens,
            self.output_tokens + other.output_tokens,
            self.cache_read_input_tokens + other.cache_read_input_tokens,
            self.cache_creation_input_tokens + other.cache_creation_input_tokens,
        )


@dataclass(frozen=True)
class Extraction:
    """The result of one successful extraction, with what it cost."""

    document: ExtractedDocument
    # The model that actually answered. Usually the requested one, but a
    # server-side fallback (ADR 0005) can hand the request to another model.
    model: str
    usage: Usage = field(default_factory=Usage)


class Extractor(Protocol):
    """Anything that can turn a document file into an ExtractedDocument."""

    # Which model produced the result: stored with each document, and needed
    # to compare models in phase 4.
    model: str

    def extract(self, path: Path) -> Extraction: ...
