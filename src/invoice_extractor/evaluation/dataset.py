"""Load an annotated dataset: documents + the data a perfect extraction returns.

Layout of a dataset folder (one JSON file per case, next to its document):

    eval/dataset/
        ti_he_clean.png
        ti_he_clean.json   {"file": "ti_he_clean.png",
                            "tags": ["hebrew", "tax_invoice"],
                            "expected": {...ExtractedDocument fields...},
                            "also_accepted": {"issuer_name": ["..."]}}

`expected` is the ground truth: what is PRINTED on the document, even when
it is wrong (a bad VAT amount stays bad: extraction copies, validation
judges). `also_accepted` lists other correct answers when the document
prints a value twice (a bilingual company name, for example).
"""

import json
from dataclasses import dataclass, field
from pathlib import Path

from invoice_extractor.domain.models import ExtractedDocument


class DatasetError(Exception):
    """The dataset folder is missing, empty or malformed."""


@dataclass(frozen=True)
class Case:
    id: str
    path: Path
    expected: ExtractedDocument
    tags: tuple[str, ...] = ()
    also_accepted: dict[str, tuple[str, ...]] = field(default_factory=dict)


def load_dataset(directory: Path) -> list[Case]:
    """Every case of the folder, sorted by id (same order on every run)."""
    if not directory.is_dir():
        raise DatasetError(f"Dataset folder not found: {directory}")

    cases = [_load_case(path) for path in sorted(directory.glob("*.json"))]
    if not cases:
        raise DatasetError(f"No case (*.json) in {directory}")
    return cases


def _load_case(path: Path) -> Case:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        document = path.parent / data["file"]
        expected = ExtractedDocument.model_validate(data["expected"])
    except (KeyError, ValueError) as exc:  # pydantic's error is a ValueError
        raise DatasetError(f"Malformed case {path.name}: {exc}") from exc
    if not document.is_file():
        raise DatasetError(f"Case {path.name}: file not found: {data['file']}")

    also_accepted = data.get("also_accepted", {})
    unknown = set(also_accepted) - set(ExtractedDocument.model_fields)
    if unknown:
        raise DatasetError(f"Case {path.name}: unknown fields {sorted(unknown)}")

    return Case(
        id=path.stem,
        path=document,
        expected=expected,
        tags=tuple(data.get("tags", ())),
        also_accepted={name: tuple(values) for name, values in also_accepted.items()},
    )
