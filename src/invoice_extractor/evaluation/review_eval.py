"""Evaluate the review agent on scripted scenarios (ADR 0015).

Each scenario starts from a dataset document and an extraction: either the
truth itself (the issues are real problems of the document: the agent must
NOT "fix" them), or the truth with one field corrupted, as a misreading
extractor would return it (the agent must find the printed value).
"""

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal

from invoice_extractor.domain.models import DocumentStatus, ExtractedDocument
from invoice_extractor.domain.validation import validate_business
from invoice_extractor.evaluation.dataset import Case
from invoice_extractor.pricing import cost_usd
from invoice_extractor.review.agent import Reviewer
from invoice_extractor.review.decision import decide

KEEP = "keep"  # real problem: stays needs_review, data unchanged
FIX = "fix"  # misread: completed, data equal to the truth
SUGGEST = "suggest"  # missed value: needs_review, the right value suggested


@dataclass(frozen=True)
class Scenario:
    id: str
    case: str  # dataset case id
    expected: str  # KEEP | FIX | SUGGEST
    corrupt: dict[str, str | None] | None = None  # field -> value as extracted
    note: str = ""


SCENARIOS = [
    Scenario("real_wrong_vat_amount", "ti_he_wrong_vat_amount", KEEP,
             note="printed VAT 665.00, should be 630.00"),
    Scenario("real_bad_vat_number", "ti_he_bad_vat_number", KEEP,
             note="printed company number fails the check digit"),
    Scenario("real_missing_allocation", "ti_he_missing_allocation", KEEP,
             note="no allocation number printed, above the threshold"),
    Scenario("real_vat_included", "hard_vat_included", KEEP,
             note="till receipt prints no subtotal"),
    Scenario("misread_vat_amount", "ti_he_clean", FIX, {"vat_amount": "2180.00"},
             note="2,160.00 read as 2180.00"),
    Scenario("misread_total", "ti_en_usd", FIX, {"total": "5682.60"},
             note="5,628.60 read with two digits swapped"),
    Scenario("misread_vat_number", "tir_he_credit_card", FIX,
             {"issuer_vat_number": "515555565"}, note="one digit misread"),
    Scenario("misread_subtotal", "ti_he_table_items", FIX, {"subtotal": "7600.00"},
             note="7,660.00 read as 7600.00"),
    Scenario("misread_year", "ti_he_short_date", FIX, {"issue_date": "2024-03-05"},
             note="05.03.26 read as 2024: VAT rate looks wrong"),
    Scenario("missed_allocation", "ti_he_clean", SUGGEST, {"allocation_number": None},
             note="allocation number printed but not extracted"),
]  # fmt: skip


@dataclass
class ScenarioResult:
    scenario: Scenario
    passed: bool
    status: str
    verdict: str | None
    detail: str
    turns: int
    cost: Decimal | None
    latency_s: float


def extraction_for(scenario: Scenario, case: Case) -> ExtractedDocument:
    if scenario.corrupt is None:
        return case.expected
    data = case.expected.model_dump(mode="json") | scenario.corrupt
    return ExtractedDocument.model_validate(data)


def run_scenario(reviewer: Reviewer, scenario: Scenario, case: Case) -> ScenarioResult:
    extracted = extraction_for(scenario, case)
    issues = validate_business(extracted)
    start = time.perf_counter()
    try:
        outcome = reviewer.review(case.path, extracted, issues)
    except Exception as exc:  # noqa: BLE001 - a failure is a result
        return ScenarioResult(
            scenario, False, "error", None, f"{type(exc).__name__}: {exc}", 0, None,
            round(time.perf_counter() - start, 1),
        )  # fmt: skip
    latency = round(time.perf_counter() - start, 1)
    decision = decide(extracted, issues, outcome.answer, outcome.model)

    if scenario.expected == KEEP:
        # Strict: even a suggestion is a failure here. On a real problem, a
        # suggested value is an invented one (the "fix" a human might accept).
        passed = (
            decision.status == DocumentStatus.NEEDS_REVIEW
            and decision.document == extracted
            and not decision.review.suggestions
        )
    elif scenario.expected == FIX:
        passed = (
            decision.status == DocumentStatus.COMPLETED
            and decision.document == case.expected
        )
    else:  # SUGGEST
        [name] = scenario.corrupt
        truth = case.expected.model_dump(mode="json")[name]
        passed = decision.status == DocumentStatus.NEEDS_REVIEW and any(
            s.field == name and s.value == truth for s in decision.review.suggestions
        )
    return ScenarioResult(
        scenario=scenario,
        passed=passed,
        status=decision.status,
        verdict=outcome.answer.verdict,
        detail=decision.review.decision,
        turns=outcome.turns,
        cost=cost_usd(outcome.model, outcome.usage),
        latency_s=latency,
    )


def run_review_eval(
    reviewer: Reviewer, cases: dict[str, Case], *, concurrency: int = 4
) -> list[ScenarioResult]:
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [
            pool.submit(run_scenario, reviewer, scenario, cases[scenario.case])
            for scenario in SCENARIOS
        ]
        return [future.result() for future in futures]


def render_review_markdown(model: str, results: list[ScenarioResult]) -> str:
    passed = sum(r.passed for r in results)
    known = [r.cost for r in results if r.cost is not None]
    total = sum(known, Decimal(0))
    lines = [
        "# Review agent evaluation",
        "",
        "Generated by `invoice-extractor eval review`. Scenarios and rules:",
        "[ADR 0015](../docs/adr/0015-review-agent.md).",
        "",
        f"- Model: `{model}`",
        f"- Passed: **{passed}/{len(results)}**",
        f"- Cost: ${total:.4f} in total, ${total / max(len(known), 1):.4f} per review",
        "",
        "Expected: **keep** = a real problem of the document, the agent must not",
        "change the data; **fix** = an extraction misread, the corrected document",
        "must equal the truth; **suggest** = a missed value, it must be suggested",
        "but not applied (a human confirms).",
        "",
        "| Scenario | Expected | Result | Verdict | Turns | Cost | What happened |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in results:
        cost = "-" if r.cost is None else f"${r.cost:.3f}"
        mark = "pass" if r.passed else "**FAIL**"
        lines.append(
            f"| {r.scenario.id} ({r.scenario.note}) | {r.scenario.expected} | {mark} "
            f"| {r.verdict or '-'} | {r.turns} | {cost} | {r.detail.replace('|', '/')} |"
        )
    return "\n".join(lines) + "\n"
