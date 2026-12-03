"""The review agent benchmark, with fake reviewers (no API call)."""

import sys
from pathlib import Path

import pytest

from invoice_extractor import cli
from invoice_extractor.evaluation import cli as eval_cli
from invoice_extractor.evaluation.dataset import load_dataset
from invoice_extractor.evaluation.review_eval import (
    FIX,
    KEEP,
    SCENARIOS,
    SUGGEST,
    render_review_markdown,
    run_review_eval,
)
from invoice_extractor.extraction.base import Usage
from invoice_extractor.review.agent import ReviewOutcome
from invoice_extractor.review.models import Correction, ReviewAnswer

REPO_DATASET = Path(__file__).resolve().parents[2] / "eval" / "dataset"


@pytest.fixture(scope="module")
def cases():
    return {case.id: case for case in load_dataset(REPO_DATASET)}


class OracleReviewer:
    """Knows the truth: puts back every field that differs from it.

    honest=False: also "fixes" real problems so the rules pass, the exact
    behaviour the benchmark must catch.
    """

    model = "claude-haiku-5-5"

    def __init__(self, cases, honest=True):
        self.truth = {case.path.name: case.expected for case in cases.values()}
        self.honest = honest

    def review(self, path, extracted, issues):
        truth = self.truth[path.name].model_dump(mode="json")
        current = extracted.model_dump(mode="json")
        corrections = [
            Correction(field=name, value=truth[name], evidence="printed")
            for name in truth
            if truth[name] != current[name]
        ]
        if not self.honest and not corrections and issues:
            corrections = [Correction(field="vat_amount", value="630.00", evidence="?")]
        answer = ReviewAnswer(
            verdict="corrected" if corrections else "confirmed_problem",
            summary="s",
            findings=[],
            corrections=corrections,
        )
        usage = Usage(input_tokens=10000, output_tokens=1000)
        return ReviewOutcome(answer, self.model, turns=2, usage=usage)


def test_every_scenario_points_to_a_real_case(cases):
    for scenario in SCENARIOS:
        assert scenario.case in cases
        assert scenario.expected in (KEEP, FIX, SUGGEST)


def test_a_perfect_reviewer_passes_everything(cases):
    results = run_review_eval(OracleReviewer(cases), cases)

    assert all(result.passed for result in results), [
        (r.scenario.id, r.detail) for r in results if not r.passed
    ]


def test_fixing_a_real_problem_fails(cases):
    results = run_review_eval(OracleReviewer(cases, honest=False), cases)

    failed = {r.scenario.id for r in results if not r.passed}
    assert "real_wrong_vat_amount" in failed  # 630 makes the maths work: forbidden


def test_agent_failure_is_a_failed_scenario(cases):
    class Broken:
        model = "m"

        def review(self, path, extracted, issues):
            raise RuntimeError("API down")

    results = run_review_eval(Broken(), cases)

    assert not any(result.passed for result in results)
    assert results[0].detail == "RuntimeError: API down"


def test_markdown(cases):
    results = run_review_eval(OracleReviewer(cases), cases)

    markdown = render_review_markdown("claude-haiku-5-5", results)

    assert f"Passed: **{len(SCENARIOS)}/{len(SCENARIOS)}**" in markdown
    assert "| misread_total" in markdown


def test_eval_review_command(monkeypatch, capsys, tmp_path, cases):
    monkeypatch.setattr(
        eval_cli, "create_claude_reviewer", lambda settings: OracleReviewer(cases)
    )
    output = tmp_path / "review.md"
    monkeypatch.setattr(
        sys, "argv",
        ["invoice-extractor", "eval", "review", "--model", "m", "--output", str(output)],
    )  # fmt: skip

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 0
    assert "# Review agent evaluation" in output.read_text(encoding="utf-8")


def test_eval_review_prints_and_fails_on_a_failed_scenario(monkeypatch, capsys, cases):
    monkeypatch.setattr(
        eval_cli,
        "create_claude_reviewer",
        lambda settings: OracleReviewer(cases, honest=False),
    )
    monkeypatch.setattr(sys, "argv", ["invoice-extractor", "eval", "review"])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 1
    assert "**FAIL**" in capsys.readouterr().out
