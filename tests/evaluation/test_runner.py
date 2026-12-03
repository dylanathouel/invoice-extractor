"""Running an extractor over cases: results, failures, budget, run files."""

from decimal import Decimal
from pathlib import Path

from invoice_extractor.evaluation.dataset import Case
from invoice_extractor.evaluation.runner import Run, prompt_version, run_case, run_eval
from invoice_extractor.extraction.base import Extraction, ExtractionError, Usage


class ScriptedExtractor:
    """Answers per file name: a document, or an exception to raise."""

    model = "claude-haiku-5-5"

    def __init__(self, answers: dict) -> None:
        self.answers = answers

    def extract(self, path: Path) -> Extraction:
        answer = self.answers[path.name]
        if isinstance(answer, Exception):
            raise answer
        usage = Usage(input_tokens=3000, output_tokens=800)  # $0.0007 on Haiku
        return Extraction(document=answer, model=self.model, usage=usage)


def make_cases(document, count: int) -> list[Case]:
    return [
        Case(id=f"case{i:02}", path=Path(f"case{i:02}.png"), expected=document)
        for i in range(count)
    ]


def test_successful_case_records_prediction_usage_and_cost(extracted_document):
    [case] = make_cases(extracted_document, 1)
    extractor = ScriptedExtractor({"case00.png": extracted_document})

    result = run_case(extractor, case)

    assert result.error is None
    assert result.predicted_document == extracted_document
    assert result.model == "claude-haiku-5-5"
    assert result.usage["output_tokens"] == 800
    assert result.cost_usd == "0.0007"


def test_failure_is_a_result_not_a_crash(extracted_document):
    [case] = make_cases(extracted_document, 1)
    extractor = ScriptedExtractor({"case00.png": ExtractionError("refused")})

    result = run_case(extractor, case)

    assert result.predicted is None
    assert result.error == "ExtractionError: refused"
    assert result.cost_usd is None


def test_run_covers_every_case_in_a_stable_order(extracted_document):
    cases = make_cases(extracted_document, 6)
    extractor = ScriptedExtractor({c.path.name: extracted_document for c in cases})
    seen = []

    run = run_eval(extractor, cases, dataset="d", concurrency=3, on_result=seen.append)

    assert [r.id for r in run.cases] == [c.id for c in cases]
    assert len(seen) == 6
    assert run.prompt_version == prompt_version()
    assert not run.stopped_by_budget


def test_budget_stops_new_calls(extracted_document):
    cases = make_cases(extracted_document, 10)
    extractor = ScriptedExtractor({c.path.name: extracted_document for c in cases})

    # One call at a time, $0.0007 each: the 3rd call reaches $0.0021.
    run = run_eval(
        extractor, cases, dataset="d", concurrency=1, max_cost=Decimal("0.002")
    )

    assert run.stopped_by_budget
    assert len(run.cases) == 3


def test_run_file_round_trip(tmp_path, extracted_document):
    cases = make_cases(extracted_document, 2)
    extractor = ScriptedExtractor(
        {"case00.png": extracted_document, "case01.png": ExtractionError("x")}
    )
    run = run_eval(extractor, cases, dataset="d")

    run.save(tmp_path / "runs" / "run.json")
    loaded = Run.load(tmp_path / "runs" / "run.json")

    assert loaded == run


def test_prompt_version_is_a_short_stable_fingerprint():
    assert prompt_version() == prompt_version()
    assert len(prompt_version()) == 12
