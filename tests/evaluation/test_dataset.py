"""Loading a dataset folder, and the committed synthetic dataset itself."""

import json
from pathlib import Path

import pytest

from invoice_extractor.evaluation.dataset import DatasetError, load_dataset

REPO_DATASET = Path(__file__).resolve().parents[2] / "eval" / "dataset"


def write_case(folder: Path, case_id: str, payload: dict, **extra) -> None:
    (folder / f"{case_id}.png").write_bytes(b"png")
    case = {"file": f"{case_id}.png", "expected": payload, **extra}
    (folder / f"{case_id}.json").write_text(json.dumps(case), encoding="utf-8")


def test_cases_are_loaded_in_id_order(tmp_path, valid_payload):
    write_case(tmp_path, "b", valid_payload, tags=["hebrew"])
    write_case(tmp_path, "a", valid_payload, also_accepted={"issuer_name": ["X"]})

    cases = load_dataset(tmp_path)

    assert [case.id for case in cases] == ["a", "b"]
    assert cases[0].also_accepted == {"issuer_name": ("X",)}
    assert cases[1].tags == ("hebrew",)
    assert cases[1].path == tmp_path / "b.png"


def test_missing_folder(tmp_path):
    with pytest.raises(DatasetError, match="not found"):
        load_dataset(tmp_path / "nope")


def test_empty_folder(tmp_path):
    with pytest.raises(DatasetError, match="No case"):
        load_dataset(tmp_path)


def test_expected_data_must_match_the_schema(tmp_path, valid_payload):
    del valid_payload["total"]
    write_case(tmp_path, "a", valid_payload)

    with pytest.raises(DatasetError, match="Malformed"):
        load_dataset(tmp_path)


def test_document_file_must_exist(tmp_path, valid_payload):
    write_case(tmp_path, "a", valid_payload)
    (tmp_path / "a.png").unlink()

    with pytest.raises(DatasetError, match="file not found"):
        load_dataset(tmp_path)


def test_also_accepted_must_name_real_fields(tmp_path, valid_payload):
    write_case(tmp_path, "a", valid_payload, also_accepted={"totl": ["1"]})

    with pytest.raises(DatasetError, match="unknown fields"):
        load_dataset(tmp_path)


def test_the_committed_dataset_is_valid():
    """Guards eval/dataset/: every case loads, and the variety is still there."""
    cases = load_dataset(REPO_DATASET)

    assert len(cases) >= 20
    tags = {tag for case in cases for tag in case.tags}
    assert {"hebrew", "english", "scan", "receipt", "tax_invoice_receipt"} <= tags
    types = {case.expected.document_type for case in cases}
    assert len(types) == 3
