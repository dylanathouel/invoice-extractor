"""`invoice-extractor eval ...` commands, with a fake extractor (no API call)."""

import shutil
import sys
from pathlib import Path

import pytest

from invoice_extractor import cli
from invoice_extractor.evaluation import cli as eval_cli
from invoice_extractor.evaluation.runner import Run
from invoice_extractor.extraction.base import Extraction, ExtractionError

REPO_DATASET = Path(__file__).resolve().parents[2] / "eval" / "dataset"


def run_cli(monkeypatch, *args: str) -> int:
    monkeypatch.setattr(sys, "argv", ["invoice-extractor", *args])
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    return exc_info.value.code


class PerfectExtractor:
    """Returns the ground truth itself: every metric at 100 %."""

    def __init__(self, cases_dir: Path, model: str) -> None:
        from invoice_extractor.evaluation.dataset import load_dataset

        self.truth = {c.path.name: c.expected for c in load_dataset(cases_dir)}
        self.model = model

    def extract(self, path: Path) -> Extraction:
        return Extraction(document=self.truth[path.name], model=self.model)


@pytest.fixture
def dataset(tmp_path) -> Path:
    """The first 3 cases of the real dataset."""
    target = tmp_path / "dataset"
    target.mkdir()
    for json_file in sorted(REPO_DATASET.glob("*.json"))[:3]:
        shutil.copy(json_file, target)
        stem = json_file.stem
        image = next(REPO_DATASET.glob(f"{stem}.[pj][np]g"))
        shutil.copy(image, target)
    return target


@pytest.fixture
def fake_models(monkeypatch, dataset):
    """create_claude_extractor returns a PerfectExtractor for the asked model."""
    models = []

    def create(settings):
        models.append(settings.extraction_model)
        return PerfectExtractor(dataset, settings.extraction_model)

    monkeypatch.setattr(eval_cli, "create_claude_extractor", create)
    return models


def test_run_writes_a_run_file(monkeypatch, capsys, tmp_path, dataset, fake_models):
    output = tmp_path / "run.json"

    code = run_cli(
        monkeypatch,
        "eval",
        "run",
        "--model",
        "claude-sonnet-5-5",
        "--dataset",
        str(dataset),
        "--output",
        str(output),
        "--limit",
        "2",
    )

    assert code == 0
    assert fake_models == ["claude-sonnet-5-5"]
    run = Run.load(output)
    assert run.model == "claude-sonnet-5-5"
    assert len(run.cases) == 2
    assert "Run saved" in capsys.readouterr().out


def test_run_default_output_goes_to_eval_runs(
    monkeypatch, tmp_path, dataset, fake_models
):
    monkeypatch.chdir(tmp_path)

    run_cli(monkeypatch, "eval", "run", "--dataset", str(dataset))

    [run_file] = (tmp_path / "eval" / "runs").glob("*.json")
    assert run_file.name.startswith(fake_models[0])


def test_run_over_budget_exits_1(monkeypatch, tmp_path, dataset):
    class Pricey(PerfectExtractor):
        model = "claude-opus-5-5"

        def extract(self, path):
            from invoice_extractor.extraction.base import Usage

            extraction = super().extract(path)
            usage = Usage(input_tokens=1_000_000)  # $4
            return Extraction(extraction.document, "claude-opus-5-5", usage)

    monkeypatch.setattr(
        eval_cli,
        "create_claude_extractor",
        lambda s: Pricey(dataset, "claude-opus-5-5"),
    )

    code = run_cli(
        monkeypatch,
        "eval",
        "run",
        "--dataset",
        str(dataset),
        "--output",
        str(tmp_path / "r.json"),
        "--max-cost",
        "1",
        "--concurrency",
        "1",
    )

    assert code == 1
    assert len(Run.load(tmp_path / "r.json").cases) == 1


@pytest.fixture
def two_runs(monkeypatch, tmp_path, dataset, fake_models):
    """A perfect baseline, and a run where every call failed."""
    good, bad = tmp_path / "good.json", tmp_path / "bad.json"
    run_cli(
        monkeypatch, "eval", "run", "--dataset", str(dataset), "--output", str(good)
    )

    class Broken(PerfectExtractor):
        def extract(self, path):
            raise ExtractionError("refused")

    monkeypatch.setattr(
        eval_cli, "create_claude_extractor", lambda s: Broken(dataset, "m")
    )
    run_cli(monkeypatch, "eval", "run", "--dataset", str(dataset), "--output", str(bad))
    return good, bad


def test_compare_passes_on_identical_runs(monkeypatch, capsys, two_runs):
    good, _ = two_runs

    assert run_cli(monkeypatch, "eval", "compare", str(good), str(good)) == 0
    assert "OK: no regression" in capsys.readouterr().out


def test_compare_fails_on_a_regression(monkeypatch, capsys, two_runs):
    good, bad = two_runs

    assert run_cli(monkeypatch, "eval", "compare", str(good), str(bad)) == 1
    out = capsys.readouterr().out
    assert "REGRESSION: field accuracy" in out
    assert "Newly wrong:" in out


def test_compare_reports_prompt_change_and_missing_cases(
    monkeypatch, capsys, tmp_path, two_runs
):
    good, _ = two_runs
    changed = Run.load(good)
    changed.prompt_version = "other"
    changed.cases = changed.cases[:1]
    changed.save(tmp_path / "changed.json")

    run_cli(monkeypatch, "eval", "compare", str(good), str(tmp_path / "changed.json"))

    out = capsys.readouterr().out
    assert "prompt or schema changed" in out
    assert "Not compared (missing)" in out


def test_report_prints_or_writes_markdown(monkeypatch, capsys, tmp_path, two_runs):
    good, bad = two_runs

    assert run_cli(monkeypatch, "eval", "report", str(good), str(bad)) == 0
    assert "# Extraction benchmark" in capsys.readouterr().out

    output = tmp_path / "RESULTS.md"
    run_cli(monkeypatch, "eval", "report", str(good), "--output", str(output))
    assert "## Accuracy per field" in output.read_text(encoding="utf-8")
