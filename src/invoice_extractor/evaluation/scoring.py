"""Compare an extraction with the ground truth, field by field (ADR 0014).

Each field gets one Outcome. Four kinds of mistakes, because they do not
have the same cost:
- MISSED: the value is printed, the model returned null. Safe: the field
  is missing, validation sends the document to review.
- HALLUCINATED: nothing is printed, the model invented a value. Dangerous:
  a made-up allocation number looks valid.
- WRONG: both have a value, they differ. Dangerous for the same reason.
- ERROR: the extraction failed, no field was produced at all.
"""

import re
import unicodedata
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from enum import StrEnum

from invoice_extractor.domain.models import ExtractedDocument
from invoice_extractor.domain.validation import validate_business

FIELDS: tuple[str, ...] = tuple(ExtractedDocument.model_fields)

# Free-text fields: compared after normalization (case, spaces, quote style).
_TEXT_FIELDS = frozenset({"issuer_name", "customer_name"})
# Identifiers: only the digits matter ("515-555-555" == "515555555").
_DIGIT_FIELDS = frozenset({"issuer_vat_number", "customer_vat_number"})

# Hebrew has its own quote marks: gershayim in בע״מ, geresh in צ׳ק.
# Models and keyboards mix them with ASCII quotes; the meaning is the same.
_QUOTES = str.maketrans({"״": '"', "”": '"', "“": '"', "׳": "'", "’": "'"})
_SPACES = re.compile(r"\s+")


class Outcome(StrEnum):
    CORRECT = "correct"
    MISSED = "missed"
    HALLUCINATED = "hallucinated"
    WRONG = "wrong"
    ERROR = "error"


Value = str | Decimal | date | None


def normalize(name: str, value: Value) -> Value:
    """The form in which two values of the field `name` are compared.

    Numbers and dates are compared as values (Decimal("12000") equals
    Decimal("12000.00")), so they need no normalization. Strings do: the
    same name can be written in several harmless ways.
    """
    if not isinstance(value, str):
        return value
    text = unicodedata.normalize("NFKC", value).translate(_QUOTES)
    if name in _DIGIT_FIELDS:
        return "".join(char for char in text if char.isdigit())
    text = _SPACES.sub(" ", text).strip()
    if name in _TEXT_FIELDS:
        return text.casefold()
    return text


def compare_field(
    name: str, expected: Value, predicted: Value, also_accepted: Sequence[str] = ()
) -> Outcome:
    if expected is None and predicted is None:
        return Outcome.CORRECT
    if predicted is None:
        return Outcome.MISSED
    if expected is None:
        return Outcome.HALLUCINATED
    accepted = [normalize(name, expected)]
    accepted += [normalize(name, value) for value in also_accepted]
    if normalize(name, predicted) in accepted:
        return Outcome.CORRECT
    return Outcome.WRONG


def score_document(
    expected: ExtractedDocument,
    predicted: ExtractedDocument | None,
    also_accepted: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, Outcome]:
    """One Outcome per field. predicted=None means the extraction failed."""
    if predicted is None:
        return dict.fromkeys(FIELDS, Outcome.ERROR)
    also_accepted = also_accepted or {}
    return {
        name: compare_field(
            name,
            getattr(expected, name),
            getattr(predicted, name),
            also_accepted.get(name, ()),
        )
        for name in FIELDS
    }


def issue_keys(document: ExtractedDocument) -> set[tuple[str, str | None]]:
    """The business issues of a document, as comparable (code, field) pairs."""
    return {(issue.code, issue.field) for issue in validate_business(document)}


def same_decision(
    expected: ExtractedDocument, predicted: ExtractedDocument | None
) -> bool:
    """Does the extraction lead to the same business decision as the truth?

    What the client sees is the status (completed / needs_review) and the
    list of issues. A wrong field that does not change them is less serious
    than one that hides a real problem, or invents a fake one.
    """
    if predicted is None:
        return False
    return issue_keys(expected) == issue_keys(predicted)
