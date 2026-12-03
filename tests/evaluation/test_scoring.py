"""Field comparison rules: what counts as the same value."""

from datetime import date
from decimal import Decimal

import pytest

from invoice_extractor.evaluation.scoring import (
    FIELDS,
    Outcome,
    compare_field,
    normalize,
    same_decision,
    score_document,
)


@pytest.mark.parametrize(
    ("name", "expected", "predicted"),
    [
        ("subtotal", Decimal("12000.00"), Decimal(12000)),  # same number
        ("issuer_vat_number", "515555555", "515-555-555"),  # digits only
        ("issuer_name", 'שקד מערכות דמו בע"מ', "שקד מערכות דמו בע״מ"),  # gershayim
        ("issuer_name", "Shaked Demo Systems Ltd", "  shaked demo  SYSTEMS ltd "),
        ("document_number", "2026-0137", "2026-0137"),
        ("issue_date", date(2026, 10, 15), date(2026, 10, 15)),
    ],
)
def test_harmless_differences_are_correct(name, expected, predicted):
    assert compare_field(name, expected, predicted) == Outcome.CORRECT


@pytest.mark.parametrize(
    ("expected", "predicted", "outcome"),
    [
        (None, None, Outcome.CORRECT),  # absent and not invented
        ("123456789", None, Outcome.MISSED),
        (None, "123456789", Outcome.HALLUCINATED),
        ("123456789", "123456780", Outcome.WRONG),
    ],
)
def test_the_four_outcomes(expected, predicted, outcome):
    assert compare_field("allocation_number", expected, predicted) == outcome


def test_document_number_keeps_its_punctuation():
    """Unlike a VAT number, "2026-0137" and "20260137" are different numbers."""
    assert compare_field("document_number", "2026-0137", "20260137") == Outcome.WRONG


def test_free_text_is_case_insensitive_but_identifiers_are_not():
    assert normalize("issuer_name", "ACME") == "acme"
    assert normalize("document_number", "INV-1") == "INV-1"


def test_another_accepted_value_is_correct():
    outcome = compare_field(
        "issuer_name",
        'שקד מערכות דמו בע"מ',
        "Shaked Demo Systems Ltd",
        also_accepted=["Shaked Demo Systems Ltd"],
    )
    assert outcome == Outcome.CORRECT


def test_score_document_gives_one_outcome_per_field(extracted_document):
    wrong = extracted_document.model_copy(update={"total": Decimal("1.00")})

    scores = score_document(extracted_document, wrong)

    assert set(scores) == set(FIELDS)
    assert scores["total"] == Outcome.WRONG
    assert sum(o == Outcome.CORRECT for o in scores.values()) == len(FIELDS) - 1


def test_failed_extraction_scores_every_field_as_error(extracted_document):
    scores = score_document(extracted_document, None)

    assert set(scores.values()) == {Outcome.ERROR}


def test_same_decision_ignores_harmless_mistakes(extracted_document):
    """A wrong customer name changes no business rule: same issues, same status."""
    renamed = extracted_document.model_copy(update={"customer_name": "Other Ltd"})

    assert same_decision(extracted_document, renamed)


def test_hiding_a_problem_is_a_different_decision(extracted_document):
    """Truth: no allocation number (needs review). Inventing one hides that."""
    truth = extracted_document.model_copy(update={"allocation_number": None})

    assert not same_decision(truth, extracted_document)
    assert not same_decision(truth, None)
