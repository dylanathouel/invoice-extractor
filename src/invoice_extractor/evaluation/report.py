"""Turn run files into metrics, regression checks and a Markdown report (ADR 0014)."""

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from invoice_extractor.evaluation.runner import CaseResult, Run
from invoice_extractor.evaluation.scoring import (
    FIELDS,
    Outcome,
    same_decision,
    score_document,
)


def score_case(result: CaseResult) -> dict[str, Outcome]:
    return score_document(
        result.expected_document, result.predicted_document, result.also_accepted
    )


def wilson_interval(successes: int, total: int, z: float = 1.96) -> tuple[float, float]:
    """95% confidence interval of a rate measured on a small sample.

    With 20 documents, "90% exact" could really be anywhere from about 70% to
    97%. Showing the interval stops us from reading too much into a 5-point
    difference between two models. Wilson, not "p +/- 2 standard errors":
    it stays inside [0, 1] and works near 0% and 100%.
    """
    if total == 0:
        return (0.0, 1.0)
    rate = successes / total
    denominator = 1 + z**2 / total
    centre = (rate + z**2 / (2 * total)) / denominator
    half = z * math.sqrt(rate * (1 - rate) / total + z**2 / (4 * total**2))
    half /= denominator
    return (max(0.0, centre - half), min(1.0, centre + half))


def percentile(values: list[float], fraction: float) -> float:
    """Nearest-rank percentile (p50 = median, p95 = slow tail)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, math.ceil(fraction * len(ordered)) - 1)
    return ordered[index]


@dataclass
class Summary:
    model: str
    prompt_version: str
    cases: int
    errors: int
    field_accuracy: dict[str, float]
    field_outcomes: dict[str, Counter]
    overall_accuracy: float  # correct fields / all fields
    exact_documents: int  # documents with every field correct
    same_decisions: int  # documents with the same issues as the truth
    tag_accuracy: dict[str, float]
    total_cost: Decimal | None  # None if a price was unknown
    latency_p50: float
    latency_p95: float
    mean_input_tokens: float
    mean_output_tokens: float
    answered_by: Counter = field(default_factory=Counter)  # shows fallbacks

    @property
    def exact_rate(self) -> float:
        return self.exact_documents / self.cases if self.cases else 0.0

    @property
    def exact_interval(self) -> tuple[float, float]:
        return wilson_interval(self.exact_documents, self.cases)

    @property
    def decision_rate(self) -> float:
        return self.same_decisions / self.cases if self.cases else 0.0

    @property
    def cost_per_document(self) -> Decimal | None:
        if self.total_cost is None or not self.cases:
            return None
        return self.total_cost / self.cases


def summarize(run: Run) -> Summary:
    outcomes: dict[str, Counter] = {name: Counter() for name in FIELDS}
    tag_scores: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    exact = decisions = errors = 0
    total_cost: Decimal | None = Decimal(0)

    for result in run.cases:
        scores = score_case(result)
        correct = sum(outcome == Outcome.CORRECT for outcome in scores.values())
        for name, outcome in scores.items():
            outcomes[name][outcome] += 1
        for tag in result.tags:
            tag_scores[tag][0] += correct
            tag_scores[tag][1] += len(scores)
        exact += correct == len(scores)
        decisions += same_decision(result.expected_document, result.predicted_document)
        errors += result.error is not None
        if result.error is None:
            if result.cost_usd is None or total_cost is None:
                total_cost = None
            else:
                total_cost += Decimal(result.cost_usd)

    n = len(run.cases)
    answered = [r for r in run.cases if r.error is None]
    correct_fields = sum(counter[Outcome.CORRECT] for counter in outcomes.values())
    return Summary(
        model=run.model,
        prompt_version=run.prompt_version,
        cases=n,
        errors=errors,
        field_accuracy={
            name: counter[Outcome.CORRECT] / n if n else 0.0
            for name, counter in outcomes.items()
        },
        field_outcomes=outcomes,
        overall_accuracy=correct_fields / (n * len(FIELDS)) if n else 0.0,
        exact_documents=exact,
        same_decisions=decisions,
        tag_accuracy={
            tag: right / total for tag, (right, total) in sorted(tag_scores.items())
        },
        total_cost=total_cost,
        latency_p50=percentile([r.latency_s for r in answered], 0.50),
        latency_p95=percentile([r.latency_s for r in answered], 0.95),
        mean_input_tokens=_mean([r.usage["input_tokens"] for r in answered]),
        mean_output_tokens=_mean([r.usage["output_tokens"] for r in answered]),
        answered_by=Counter(r.model for r in answered),
    )


def _mean(values: list[int]) -> float:
    return sum(values) / len(values) if values else 0.0


# --- Regression check ---------------------------------------------------------


@dataclass
class FieldChange:
    case: str
    field: str
    before: Outcome
    after: Outcome


@dataclass
class Comparison:
    baseline: Summary
    current: Summary
    regressions: list[str]  # why the check fails; empty = pass
    newly_wrong: list[FieldChange]
    newly_right: list[FieldChange]
    missing_cases: list[str]  # in the baseline, not in the current run

    @property
    def ok(self) -> bool:
        return not self.regressions


def compare_runs(
    baseline: Run,
    current: Run,
    *,
    tolerance: float = 0.02,
    field_tolerance: float = 0.10,
) -> Comparison:
    """Fail if the current run is clearly worse than the baseline.

    Two thresholds, because LLM output varies a little between identical
    runs: a single flipped field must not fail the check (noise), a real
    drop must. `tolerance` applies to the overall field accuracy and to the
    same-decision rate; `field_tolerance` (looser, fewer samples) to each
    field. Only cases present in both runs are compared.
    """
    current_by_id = {result.id: result for result in current.cases}
    common_ids = [r.id for r in baseline.cases if r.id in current_by_id]
    missing = [r.id for r in baseline.cases if r.id not in current_by_id]

    old = summarize(_subset(baseline, common_ids))
    new = summarize(_subset(current, common_ids))

    regressions = []
    if old.overall_accuracy - new.overall_accuracy > tolerance:
        regressions.append(
            f"field accuracy {old.overall_accuracy:.1%} -> {new.overall_accuracy:.1%}"
        )
    if old.decision_rate - new.decision_rate > tolerance:
        regressions.append(
            f"same decision {old.decision_rate:.1%} -> {new.decision_rate:.1%}"
        )
    for name in FIELDS:
        before, after = old.field_accuracy[name], new.field_accuracy[name]
        if before - after > field_tolerance:
            regressions.append(f"{name} {before:.1%} -> {after:.1%}")

    newly_wrong, newly_right = [], []
    baseline_by_id = {result.id: result for result in baseline.cases}
    for case_id in common_ids:
        before_scores = score_case(baseline_by_id[case_id])
        after_scores = score_case(current_by_id[case_id])
        for name in FIELDS:
            before, after = before_scores[name], after_scores[name]
            change = FieldChange(case_id, name, before, after)
            if before == Outcome.CORRECT and after != Outcome.CORRECT:
                newly_wrong.append(change)
            elif before != Outcome.CORRECT and after == Outcome.CORRECT:
                newly_right.append(change)

    return Comparison(old, new, regressions, newly_wrong, newly_right, missing)


def _subset(run: Run, ids: list[str]) -> Run:
    wanted = set(ids)
    return Run(
        model=run.model,
        dataset=run.dataset,
        prompt_version=run.prompt_version,
        started_at=run.started_at,
        cases=[result for result in run.cases if result.id in wanted],
    )


# --- Markdown report -----------------------------------------------------------


def _pct(value: float) -> str:
    return f"{value:.1%}"


def _money(value: Decimal | None, digits: int = 4) -> str:
    return "unknown" if value is None else f"${value:.{digits}f}"


def render_markdown(runs: list[Run], *, title: str = "Extraction benchmark") -> str:
    """The public benchmark page: one column per model."""
    summaries = [summarize(run) for run in runs]
    models = [summary.model for summary in summaries]
    lines = [
        f"# {title}",
        "",
        "Generated by `invoice-extractor eval report`. Method, metrics and limits:",
        "[ADR 0014](../docs/adr/0014-evaluation-harness.md).",
        "",
        (
            f"- Documents: {summaries[0].cases if summaries else 0} "
            "(synthetic, fictitious; see `eval/dataset/`)"
        ),
        f"- Prompt version: {', '.join(sorted({s.prompt_version for s in summaries}))}",
        f"- Runs: {', '.join(sorted({run.started_at[:10] for run in runs}))}",
        "",
        "## Summary",
        "",
        (
            "| Model | Field accuracy | Exact documents (95% CI) | Same decision "
            "| Failed calls | Cost / document | Latency p50 / p95 |"
        ),
        "|---|---|---|---|---|---|---|",
    ]
    for s in summaries:
        low, high = s.exact_interval
        lines.append(
            f"| `{s.model}` | {_pct(s.overall_accuracy)} "
            f"| {s.exact_documents}/{s.cases} ({low:.0%}-{high:.0%}) "
            f"| {s.same_decisions}/{s.cases} | {s.errors} "
            f"| {_money(s.cost_per_document)} "
            f"| {s.latency_p50:.1f} s / {s.latency_p95:.1f} s |"
        )

    lines += [
        "",
        (
            "*Field accuracy*: share of (document, field) pairs extracted exactly. "
            f"*Exact documents*: all {len(FIELDS)} fields right. *Same decision*: "
            "the extraction produces the same business issues as the truth, so the "
            "document gets the same status (completed / needs_review)."
        ),
        "",
        "## Accuracy per field",
        "",
        "| Field | " + " | ".join(f"`{m}`" for m in models) + " |",
        "|---|" + "---|" * len(models),
    ]
    for name in FIELDS:
        cells = [_pct(s.field_accuracy[name]) for s in summaries]
        lines.append(f"| {name} | " + " | ".join(cells) + " |")

    tags = sorted({tag for s in summaries for tag in s.tag_accuracy})
    lines += [
        "",
        "## Field accuracy per document kind",
        "",
        "| Tag | " + " | ".join(f"`{m}`" for m in models) + " |",
        "|---|" + "---|" * len(models),
    ]
    for tag in tags:
        cells = [
            _pct(s.tag_accuracy[tag]) if tag in s.tag_accuracy else "-"
            for s in summaries
        ]
        lines.append(f"| {tag} | " + " | ".join(cells) + " |")

    lines += [
        "",
        "## Mistakes by kind",
        "",
        "| Model | Missed | Hallucinated | Wrong | Failed call |",
        "|---|---|---|---|---|",
    ]
    for s in summaries:
        total = Counter()
        for counter in s.field_outcomes.values():
            total.update(counter)
        lines.append(
            f"| `{s.model}` | {total[Outcome.MISSED]} | {total[Outcome.HALLUCINATED]} "
            f"| {total[Outcome.WRONG]} | {s.errors} |"
        )

    lines += ["", "## Every mistake", ""]
    for run in runs:
        lines += [f"### `{run.model}`", ""]
        mistakes = _mistakes(run)
        if not mistakes:
            lines += ["No mistake.", ""]
            continue
        lines += [
            "| Case | Field | Expected | Extracted | Kind |",
            "|---|---|---|---|---|",
        ]
        lines += mistakes
        lines.append("")

    lines += [
        "## Cost and tokens",
        "",
        "| Model | Total cost | Mean input tokens | Mean output tokens | Answered by |",
        "|---|---|---|---|---|",
    ]
    for s in summaries:
        answered = ", ".join(f"`{m}` x{n}" for m, n in s.answered_by.most_common())
        lines.append(
            f"| `{s.model}` | {_money(s.total_cost)} | {s.mean_input_tokens:.0f} "
            f"| {s.mean_output_tokens:.0f} | {answered or '-'} |"
        )
    return "\n".join(lines) + "\n"


def _mistakes(run: Run) -> list[str]:
    rows = []
    for result in run.cases:
        if result.error is not None:
            rows.append(f"| {result.id} | (all) | | {_cell(result.error)} | error |")
            continue
        for name, outcome in score_case(result).items():
            if outcome != Outcome.CORRECT:
                expected = result.expected.get(name)
                predicted = (result.predicted or {}).get(name)
                rows.append(
                    f"| {result.id} | {name} | {_cell(expected)} "
                    f"| {_cell(predicted)} | {outcome} |"
                )
    return rows


def _cell(value: object) -> str:
    """A value that is safe inside a Markdown table cell."""
    if value is None:
        return "null"
    return f"`{str(value).replace('|', '/')}`"
