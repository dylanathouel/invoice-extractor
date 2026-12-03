"""The agent proposes, the rules decide (ADR 0015)."""

from decimal import Decimal

from invoice_extractor.domain.models import DocumentStatus
from invoice_extractor.domain.validation import validate_business
from invoice_extractor.review.decision import decide
from invoice_extractor.review.models import Correction, ReviewAnswer


def answer(*corrections, verdict="corrected"):
    return ReviewAnswer(
        verdict=verdict,
        summary="s",
        findings=[],
        corrections=list(corrections),
    )


def misread(extracted_document):
    """The VAT amount read as 2180 instead of 2160: two issues."""
    document = extracted_document.model_copy(update={"vat_amount": Decimal("2180.00")})
    return document, validate_business(document)


def test_correction_that_fixes_every_issue_is_applied(extracted_document):
    document, issues = misread(extracted_document)
    fix = Correction(field="vat_amount", value="2160.00", evidence='מע"מ 18% 2,160.00')

    decision = decide(document, issues, answer(fix), "m")

    assert decision.status == DocumentStatus.COMPLETED
    assert decision.document == extracted_document
    assert decision.issues == []
    [applied] = decision.review.applied
    assert (applied.field, applied.before, applied.after) == (
        "vat_amount",
        "2180.00",
        "2160.00",
    )
    assert decision.review.suggestions == []
    assert decision.review.issues_before == issues


def test_no_correction_leaves_the_document_for_a_human(extracted_document):
    document, issues = misread(extracted_document)

    decision = decide(document, issues, answer(verdict="confirmed_problem"), "m")

    assert decision.status == DocumentStatus.NEEDS_REVIEW
    assert decision.document == document
    assert decision.issues == issues
    assert "No correction" in decision.review.decision


def test_filling_an_empty_field_is_only_a_suggestion(extracted_document):
    """Finding a missing allocation number is what a hallucination looks like."""
    document = extracted_document.model_copy(update={"allocation_number": None})
    issues = validate_business(document)
    fill = Correction(field="allocation_number", value="123456789", evidence="?")

    decision = decide(document, issues, answer(fill), "m")

    assert decision.status == DocumentStatus.NEEDS_REVIEW
    assert decision.document.allocation_number is None
    assert decision.review.suggestions == [fill]
    assert decision.review.applied == []
    assert "fills an empty field (allocation_number)" in decision.review.decision


def test_correction_that_leaves_issues_is_not_applied(extracted_document):
    """No half-edits: making the maths work on one field is not enough."""
    document, issues = misread(extracted_document)
    partial = Correction(field="total", value="14180.00", evidence="14,180.00")

    decision = decide(document, issues, answer(partial), "m")

    assert decision.status == DocumentStatus.NEEDS_REVIEW
    assert decision.document == document
    assert "issues would remain (vat_amount_mismatch)" in decision.review.decision


def test_invalid_correction_is_not_applied(extracted_document):
    document, issues = misread(extracted_document)
    bad = Correction(field="vat_amount", value="two thousand", evidence="x")

    decision = decide(document, issues, answer(bad), "m")

    assert decision.status == DocumentStatus.NEEDS_REVIEW
    assert decision.review.decision.startswith("Not applied: Invalid corrected value")
