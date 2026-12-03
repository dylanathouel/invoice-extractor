"""Decide what the agent's answer changes (ADR 0015). Pure function, no I/O.

The agent proposes, the rules decide. Its corrections are applied only if:
1. none of them fills a field the extraction left empty. A misread digit is
   the typical extraction mistake a second look fixes; "I found the missing
   allocation number" is exactly what a hallucination looks like. Those
   stay suggestions for a human;
2. the corrected document passes EVERY business rule. The agent can close a
   case, never half-edit one.
"""

from dataclasses import dataclass

from invoice_extractor.domain.models import DocumentStatus, ExtractedDocument
from invoice_extractor.domain.validation import ValidationIssue, validate_business
from invoice_extractor.review.models import (
    AppliedCorrection,
    Correction,
    ReviewAnswer,
    StoredReview,
)
from invoice_extractor.review.tools import ToolError, apply_corrections


@dataclass(frozen=True)
class Decision:
    document: ExtractedDocument
    issues: list[ValidationIssue]
    status: DocumentStatus
    review: StoredReview


def decide(
    extracted: ExtractedDocument,
    issues: list[ValidationIssue],
    answer: ReviewAnswer,
    model: str,
) -> Decision:
    fills_empty = [
        c for c in answer.corrections if getattr(extracted, c.field, None) is None
    ]
    reason, applied = _check(extracted, answer.corrections, fills_empty)

    document, new_issues = extracted, issues
    if applied:
        document = apply_corrections(extracted, answer.corrections)
        new_issues = []  # checked by _check: the corrected document is clean
    review = StoredReview(
        verdict=answer.verdict,
        summary=answer.summary,
        findings=answer.findings,
        applied=[_applied(extracted, c) for c in answer.corrections] if applied else [],
        suggestions=[] if applied else list(answer.corrections),
        decision=reason,
        issues_before=issues,
        model=model,
    )
    status = DocumentStatus.COMPLETED if applied else DocumentStatus.NEEDS_REVIEW
    return Decision(document, new_issues, status, review)


def _check(
    extracted: ExtractedDocument,
    corrections: list[Correction],
    fills_empty: list[Correction],
) -> tuple[str, bool]:
    """(reason, apply?)"""
    if not corrections:
        return "No correction proposed: the issues stay for a human", False
    if fills_empty:
        names = ", ".join(c.field for c in fills_empty)
        return (
            f"Not applied: fills an empty field ({names}), a human must confirm",
            False,
        )
    try:
        corrected = apply_corrections(extracted, corrections)
    except ToolError as exc:
        return f"Not applied: {exc}", False
    remaining = validate_business(corrected)
    if remaining:
        codes = ", ".join(issue.code for issue in remaining)
        return f"Not applied: issues would remain ({codes})", False
    return "Applied: the corrected document passes every business rule", True


def _applied(extracted: ExtractedDocument, correction: Correction) -> AppliedCorrection:
    before = extracted.model_dump(mode="json")[correction.field]
    return AppliedCorrection(
        field=correction.field,
        before=before,
        after=correction.value,
        evidence=correction.evidence,
    )
