"""Run an extractor over a dataset and record the raw results (ADR 0014).

A run stores what the model RETURNED, not scores. Scores are computed later
from the run file (report.py): when the scoring rules improve, old runs are
scored again for free, without paying for new LLM calls.
"""

import hashlib
import json
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from invoice_extractor.domain.models import ExtractedDocument
from invoice_extractor.evaluation.dataset import Case
from invoice_extractor.extraction.base import Extractor, Usage
from invoice_extractor.extraction.claude import OUTPUT_SCHEMA
from invoice_extractor.extraction.prompt import SYSTEM_PROMPT, USER_INSTRUCTION
from invoice_extractor.pricing import cost_usd


def prompt_version() -> str:
    """A short fingerprint of everything sent to the model besides the document.

    Two runs with the same fingerprint used the same prompt and schema, so a
    difference between them comes from the model (or from chance).
    """
    content = json.dumps(
        [SYSTEM_PROMPT, USER_INSTRUCTION, OUTPUT_SCHEMA], sort_keys=True
    )
    return hashlib.sha256(content.encode()).hexdigest()[:12]


@dataclass
class CaseResult:
    id: str
    tags: list[str]
    expected: dict
    also_accepted: dict[str, list[str]]
    predicted: dict | None  # None: the extraction failed
    error: str | None
    model: str | None  # the model that answered
    latency_s: float
    usage: dict = field(default_factory=lambda: asdict(Usage()))
    cost_usd: str | None = None  # Decimal as a string, like every amount

    @property
    def expected_document(self) -> ExtractedDocument:
        return ExtractedDocument.model_validate(self.expected)

    @property
    def predicted_document(self) -> ExtractedDocument | None:
        if self.predicted is None:
            return None
        return ExtractedDocument.model_validate(self.predicted)


@dataclass
class Run:
    model: str
    dataset: str
    prompt_version: str
    started_at: str
    stopped_by_budget: bool = False
    cases: list[CaseResult] = field(default_factory=list)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(asdict(self), indent=2, ensure_ascii=False)
        path.write_text(text + "\n", encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "Run":
        data = json.loads(path.read_text(encoding="utf-8"))
        cases = [CaseResult(**case) for case in data.pop("cases")]
        return cls(**data, cases=cases)


def run_case(extractor: Extractor, case: Case) -> CaseResult:
    """Extract one document. Never raises: a failure is a result too."""
    start = time.perf_counter()
    predicted = error = model = cost = None
    usage = Usage()
    try:
        extraction = extractor.extract(case.path)
    except Exception as exc:  # noqa: BLE001 - every failure is measured
        error = f"{type(exc).__name__}: {exc}"
    else:
        predicted = extraction.document.model_dump(mode="json")
        model = extraction.model
        usage = extraction.usage
        price = cost_usd(model, usage)
        cost = None if price is None else str(price)
    return CaseResult(
        id=case.id,
        tags=list(case.tags),
        expected=case.expected.model_dump(mode="json"),
        also_accepted={
            name: list(values) for name, values in case.also_accepted.items()
        },
        predicted=predicted,
        error=error,
        model=model,
        latency_s=round(time.perf_counter() - start, 3),
        usage=asdict(usage),
        cost_usd=cost,
    )


def run_eval(
    extractor: Extractor,
    cases: list[Case],
    *,
    dataset: str,
    concurrency: int = 4,
    max_cost: Decimal | None = None,
    on_result: Callable[[CaseResult], None] | None = None,
) -> Run:
    """Extract every case, a few at a time, and stop early if over budget.

    Threads, not processes: each call waits on the network, the CPU is idle.
    The budget is checked after each result; calls already started still
    finish, so the real cost can exceed max_cost by up to `concurrency` calls.
    """
    run = Run(
        model=extractor.model,
        dataset=dataset,
        prompt_version=prompt_version(),
        started_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )
    spent = Decimal(0)
    remaining = iter(cases)
    running: set[Future[CaseResult]] = set()

    with ThreadPoolExecutor(max_workers=concurrency) as pool:

        def start_more() -> None:
            while len(running) < concurrency and not run.stopped_by_budget:
                case = next(remaining, None)
                if case is None:
                    return
                running.add(pool.submit(run_case, extractor, case))

        start_more()
        while running:
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in done:
                running.remove(future)
                result = future.result()
                run.cases.append(result)
                spent += Decimal(result.cost_usd or 0)
                if on_result is not None:
                    on_result(result)
            if max_cost is not None and spent >= max_cost:
                run.stopped_by_budget = True
            start_more()

    run.cases.sort(key=lambda result: result.id)  # stable order in the file
    return run
