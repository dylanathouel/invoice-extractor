"""Metrics, regression check and Markdown report, computed from run files."""

from decimal import Decimal

import pytest

from invoice_extractor.evaluation.report import (
    compare_runs,
    percentile,
    render_markdown,
    summarize,
    wilson_interval,
)
from invoice_extractor.evaluation.runner import CaseResult, Run
from invoice_extractor.evaluation.scoring import FIELDS, Outcome


def result(case_id, expected, predicted=None, *, error=None, cost="0.01", tags=()):
    return CaseResult(
        id=case_id,
        tags=list(tags),
        expected=expected.model_dump(mode="json"),
        also_accepted={},
        predicted=None if predicted is None else predicted.model_dump(mode="json"),
        error=error,
        model=None if error else "claude-haiku-5-5",
        latency_s=float(len(case_id)),
        usage={
            "input_tokens": 3000,
            "output_tokens": 800,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        },
        cost_usd=None if error else cost,
    )


def make_run(*cases, model="claude-haiku-5-5"):
    return Run(
        model=model,
        dataset="d",
        prompt_version="abc",
        started_at="2026-12-03T10:00:00+00:00",
        cases=list(cases),
    )


@pytest.fixture
def doc(extracted_document):
    return extracted_document


@pytest.fixture
def no_allocation(doc):
    """Same document, allocation number left out: a different business decision."""
    return doc.model_copy(update={"allocation_number": None})


def test_summary_metrics(doc, no_allocation):
    run = make_run(
        result("a", doc, doc, tags=["hebrew"]),  # perfect
        result("b", doc, no_allocation, tags=["hebrew", "scan"]),  # 1 field missed
        result("c", doc, error="ExtractionError: refused"),  # failed call
    )

    s = summarize(run)

    assert s.cases == 3
    assert s.errors == 1
    assert s.exact_documents == 1
    assert s.same_decisions == 1  # b hides the missing allocation, c failed
    assert s.field_accuracy["allocation_number"] == pytest.approx(1 / 3)
    assert s.field_accuracy["total"] == pytest.approx(2 / 3)
    assert s.field_outcomes["allocation_number"][Outcome.MISSED] == 1
    assert s.overall_accuracy == pytest.approx(
        (2 * len(FIELDS) - 1) / (3 * len(FIELDS))
    )
    assert s.tag_accuracy["scan"] == pytest.approx((len(FIELDS) - 1) / len(FIELDS))
    assert s.total_cost == Decimal("0.02")  # failed calls cost nothing here
    assert s.cost_per_document == Decimal("0.02") / 3
    assert s.answered_by == {"claude-haiku-5-5": 2}


def test_unknown_price_makes_the_total_unknown(doc):
    s = summarize(make_run(result("a", doc, doc, cost=None)))

    assert s.total_cost is None
    assert s.cost_per_document is None


def test_wilson_interval_is_wide_on_small_samples():
    low, high = wilson_interval(18, 20)  # 90 %

    assert 0.65 < low < 0.75
    assert 0.95 < high < 1.0
    assert wilson_interval(0, 0) == (0.0, 1.0)
    assert wilson_interval(20, 20)[1] == 1.0


def test_percentile():
    assert percentile([], 0.5) == 0.0
    assert percentile([3.0, 1.0, 2.0], 0.5) == 2.0
    assert percentile([float(i) for i in range(1, 21)], 0.95) == 19.0


# --- Regression check ----------------------------------------------------------


def test_identical_runs_pass(doc):
    run = make_run(result("a", doc, doc), result("b", doc, doc))

    comparison = compare_runs(run, run)

    assert comparison.ok
    assert comparison.newly_wrong == comparison.newly_right == []


def test_a_clear_drop_fails_and_names_the_field(doc, no_allocation):
    baseline = make_run(*(result(f"c{i}", doc, doc) for i in range(5)))
    current = make_run(
        result("c0", doc, no_allocation),
        result("c1", doc, no_allocation),
        *(result(f"c{i}", doc, doc) for i in range(2, 5)),
    )

    comparison = compare_runs(baseline, current)

    assert not comparison.ok
    assert any("allocation_number" in r for r in comparison.regressions)
    assert any("same decision" in r for r in comparison.regressions)
    assert [(c.case, c.field) for c in comparison.newly_wrong] == [
        ("c0", "allocation_number"),
        ("c1", "allocation_number"),
    ]


def test_one_flipped_field_is_noise_within_tolerance(doc, no_allocation):
    cases = [result(f"c{i:02}", doc, doc) for i in range(20)]
    baseline = make_run(*cases)
    current = make_run(result("c00", doc, no_allocation), *cases[1:])

    comparison = compare_runs(baseline, current, tolerance=0.06)

    assert comparison.ok  # 1 field of 280, 1 decision of 20: noise
    assert len(comparison.newly_wrong) == 1


def test_improvements_are_listed(doc, no_allocation):
    baseline = make_run(result("a", doc, no_allocation))
    current = make_run(result("a", doc, doc))

    comparison = compare_runs(baseline, current)

    assert comparison.ok
    assert [c.field for c in comparison.newly_right] == ["allocation_number"]


def test_only_common_cases_are_compared(doc):
    baseline = make_run(result("a", doc, doc), result("b", doc, doc))
    current = make_run(result("a", doc, doc))

    comparison = compare_runs(baseline, current)

    assert comparison.ok
    assert comparison.missing_cases == ["b"]


# --- Markdown -------------------------------------------------------------------


def test_report_has_one_column_per_model_and_lists_mistakes(doc, no_allocation):
    haiku = make_run(result("a", doc, no_allocation, tags=["hebrew"]))
    opus = make_run(result("a", doc, doc, tags=["hebrew"]), model="claude-opus-5-5")
    failed = make_run(result("a", doc, error="Boom | x"), model="m")

    markdown = render_markdown([haiku, opus, failed])

    assert "| allocation_number | 0.0% | 100.0% | 0.0% |" in markdown
    assert "| a | allocation_number | `123456789` | null | missed |" in markdown
    assert "No mistake." in markdown  # the opus section
    assert "`Boom / x`" in markdown  # a | would break the table
    assert "| hebrew |" in markdown
