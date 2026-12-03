"""`invoice-extractor eval ...` commands (ADR 0014).

uv run invoice-extractor eval run --model claude-haiku-5-5 --max-cost 1
uv run invoice-extractor eval compare eval/baselines/claude-opus-5-5.json eval/runs/new.json
uv run invoice-extractor eval report eval/baselines/*.json --output eval/RESULTS.md
uv run invoice-extractor eval review --output eval/REVIEW_RESULTS.md
"""

import argparse
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from invoice_extractor.config import get_settings
from invoice_extractor.evaluation.dataset import load_dataset
from invoice_extractor.evaluation.report import compare_runs, render_markdown
from invoice_extractor.evaluation.review_eval import (
    render_review_markdown,
    run_review_eval,
)
from invoice_extractor.evaluation.runner import CaseResult, Run, run_eval
from invoice_extractor.extraction.claude import create_claude_extractor
from invoice_extractor.review.agent import create_claude_reviewer

DEFAULT_DATASET = Path("eval/dataset")
RUNS_DIR = Path("eval/runs")  # gitignored: promote a run to eval/baselines/


def add_commands(commands: argparse._SubParsersAction) -> None:
    evaluation = commands.add_parser(
        "eval", help="Measure extraction accuracy on an annotated dataset"
    )
    sub = evaluation.add_subparsers(dest="eval_command", required=True)

    run = sub.add_parser("run", help="Extract every document of the dataset (paid)")
    run.add_argument("--model", help="Model id (default: EXTRACTION_MODEL)")
    run.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    run.add_argument("--output", type=Path, help="Run file (default: eval/runs/...)")
    run.add_argument("--concurrency", type=int, default=4)
    run.add_argument(
        "--max-cost",
        type=Decimal,
        help="Stop starting new documents once this many USD are spent",
    )
    run.add_argument("--limit", type=int, help="Only the first N documents")
    run.set_defaults(handler=_run)

    compare = sub.add_parser(
        "compare", help="Exit 1 if a run is worse than its baseline"
    )
    compare.add_argument("baseline", type=Path)
    compare.add_argument("current", type=Path)
    compare.add_argument("--tolerance", type=float, default=0.02)
    compare.add_argument("--field-tolerance", type=float, default=0.10)
    compare.set_defaults(handler=_compare)

    review = sub.add_parser("review", help="Evaluate the review agent (paid)")
    review.add_argument("--model", help="Model id (default: REVIEW_MODEL)")
    review.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    review.add_argument("--output", type=Path, help="Markdown file (default: print)")
    review.set_defaults(handler=_review)

    report = sub.add_parser("report", help="Write the Markdown benchmark page")
    report.add_argument("runs", type=Path, nargs="+")
    report.add_argument("--output", type=Path, help="Default: print it")
    report.set_defaults(handler=_report)


def _run(args: argparse.Namespace) -> int:
    settings = get_settings()
    if args.model:
        settings = settings.model_copy(update={"extraction_model": args.model})
    extractor = create_claude_extractor(settings)
    cases = load_dataset(args.dataset)[: args.limit]

    def progress(result: CaseResult) -> None:
        status = f"ERROR {result.error}" if result.error else f"${result.cost_usd}"
        print(f"  {result.id}: {result.latency_s:.1f} s, {status}", file=sys.stderr)

    print(f"{len(cases)} documents with {extractor.model}", file=sys.stderr)
    run = run_eval(
        extractor,
        cases,
        dataset=str(args.dataset),
        concurrency=args.concurrency,
        max_cost=args.max_cost,
        on_result=progress,
    )
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    output = args.output or RUNS_DIR / f"{extractor.model}-{stamp}.json"
    run.save(output)
    print(f"Run saved to {output}")
    if run.stopped_by_budget:
        print("Stopped early: --max-cost reached", file=sys.stderr)
        return 1
    return 0


def _compare(args: argparse.Namespace) -> int:
    baseline, current = Run.load(args.baseline), Run.load(args.current)
    result = compare_runs(
        baseline,
        current,
        tolerance=args.tolerance,
        field_tolerance=args.field_tolerance,
    )
    old, new = result.baseline, result.current
    print(f"Baseline {old.model}: field accuracy {old.overall_accuracy:.1%}")
    print(f"Current  {new.model}: field accuracy {new.overall_accuracy:.1%}")
    if old.prompt_version != new.prompt_version:
        print("Note: the prompt or schema changed between the two runs")
    if result.missing_cases:
        print(f"Not compared (missing): {', '.join(result.missing_cases)}")
    for title, changes in (
        ("Newly wrong", result.newly_wrong),
        ("Newly right", result.newly_right),
    ):
        for change in changes:
            print(
                f"{title}: {change.case} {change.field} ({change.before} -> {change.after})"
            )

    if result.ok:
        print("OK: no regression")
        return 0
    for regression in result.regressions:
        print(f"REGRESSION: {regression}")
    return 1


def _review(args: argparse.Namespace) -> int:
    settings = get_settings()
    if args.model:
        settings = settings.model_copy(update={"review_model": args.model})
    reviewer = create_claude_reviewer(settings)
    cases = {case.id: case for case in load_dataset(args.dataset)}
    results = run_review_eval(reviewer, cases)
    markdown = render_review_markdown(reviewer.model, results)
    if args.output:
        args.output.write_text(markdown, encoding="utf-8")
        print(f"Report written to {args.output}")
    else:
        print(markdown, end="")
    return 0 if all(result.passed for result in results) else 1


def _report(args: argparse.Namespace) -> int:
    markdown = render_markdown([Run.load(path) for path in args.runs])
    if args.output:
        args.output.write_text(markdown, encoding="utf-8")
        print(f"Report written to {args.output}")
    else:
        print(markdown, end="")
    return 0
