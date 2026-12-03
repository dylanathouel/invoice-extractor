"""What the review agent answers, and what is stored (ADR 0015)."""

from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from invoice_extractor.domain.validation import ValidationIssue


class Verdict(StrEnum):
    CORRECTED = "corrected"  # the extraction misread the document
    CONFIRMED_PROBLEM = "confirmed_problem"  # the document itself is wrong
    UNSURE = "unsure"  # the image is not clear enough to tell


class Correction(BaseModel):
    """A field the agent read differently, with the printed text as proof."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    field: str
    value: str | None  # as JSON would carry it: "2160.00", "2026-10-15"...
    evidence: str


class Finding(BaseModel):
    """The agent's explanation of one validation issue, for the human reviewer."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    issue_code: str
    explanation: str


class ReviewAnswer(BaseModel):
    """The input of the submit_review tool: the agent's final answer."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    verdict: Verdict
    summary: str
    findings: list[Finding]
    corrections: list[Correction]


class AppliedCorrection(BaseModel):
    field: str
    before: str | None
    after: str | None
    evidence: str


class StoredReview(BaseModel):
    """Saved with the document and shown by the API: the audit trail."""

    verdict: Verdict
    summary: str
    findings: list[Finding]
    applied: list[AppliedCorrection]  # changed the extracted data
    suggestions: list[Correction]  # NOT applied: a human must confirm them
    decision: str  # why the corrections were applied or not
    issues_before: list[ValidationIssue]
    model: str
