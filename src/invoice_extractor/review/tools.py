"""The tools the review agent can call (ADR 0015).

Each tool is deterministic Python: exact arithmetic, the check digit, the
tax tables, our own business rules. The LLM reads the document and reasons;
it never computes. Tool definitions use strict mode: the API guarantees the
input matches the schema.
"""

import json
from datetime import date
from decimal import Decimal, InvalidOperation

from pydantic import ValidationError

from invoice_extractor.domain.models import ExtractedDocument
from invoice_extractor.domain.tax_rules import allocation_threshold_at, vat_rate_at
from invoice_extractor.domain.validation import validate_business
from invoice_extractor.domain.vat_number import is_valid_vat_number
from invoice_extractor.review.models import Correction, Verdict

FIELDS = list(ExtractedDocument.model_fields)
_NULLABLE_STRING = {"anyOf": [{"type": "string"}, {"type": "null"}]}


def _tool(name: str, description: str, properties: dict) -> dict:
    return {
        "name": name,
        "description": description,
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        },
    }


_CORRECTIONS_SCHEMA = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "field": {"type": "string", "enum": FIELDS},
            "value": _NULLABLE_STRING,
            "evidence": {
                "type": "string",
                "description": "The exact text printed on the document",
            },
        },
        "required": ["field", "value", "evidence"],
        "additionalProperties": False,
    },
}

TOOLS = [
    _tool(
        "check_vat_number",
        "Check the check digit of an Israeli VAT / company number (ח.פ, ע.מ).",
        {"number": {"type": "string"}},
    ),
    _tool(
        "tax_rules_on",
        "The VAT rate and the allocation number threshold in force on a date.",
        {"date": {"type": "string", "description": "YYYY-MM-DD"}},
    ),
    _tool(
        "check_amounts",
        "Exact arithmetic: expected VAT amount (subtotal x rate) and total "
        "(subtotal + VAT), and the gaps with the given amounts.",
        {
            "subtotal": {"type": "string"},
            "vat_rate": {"type": "string", "description": "A fraction: 0.18"},
            "vat_amount": {"type": "string"},
            "total": {"type": "string"},
        },
    ),
    _tool(
        "validate_corrections",
        "Apply corrections to the extracted data and run the business rules "
        "again. Returns the issues that would remain. Changes nothing.",
        {"corrections": _CORRECTIONS_SCHEMA},
    ),
    _tool(
        "submit_review",
        "Give your final answer. Call it exactly once, at the end.",
        {
            "verdict": {"type": "string", "enum": [v.value for v in Verdict]},
            "summary": {"type": "string"},
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "issue_code": {"type": "string"},
                        "explanation": {"type": "string"},
                    },
                    "required": ["issue_code", "explanation"],
                    "additionalProperties": False,
                },
            },
            "corrections": _CORRECTIONS_SCHEMA,
        },
    ),
]


class ToolError(Exception):
    """Bad tool input: returned to the model as an error, so it can fix it."""


def apply_corrections(
    document: ExtractedDocument, corrections: list[Correction]
) -> ExtractedDocument:
    """The document with the corrections applied; ToolError if a value is invalid."""
    data = document.model_dump(mode="json")
    for correction in corrections:
        if correction.field not in data:
            raise ToolError(f"Unknown field: {correction.field}")
        data[correction.field] = correction.value
    try:
        return ExtractedDocument.model_validate(data)
    except ValidationError as exc:
        raise ToolError(f"Invalid corrected value: {exc}") from exc


def _decimal(value: str, name: str) -> Decimal:
    try:
        return Decimal(value.replace(",", ""))
    except InvalidOperation as exc:
        raise ToolError(f"{name} is not a number: {value!r}") from exc


def run_tool(name: str, arguments: dict, document: ExtractedDocument) -> str:
    """Run one tool and return its result as JSON text (the tool_result content)."""
    if name == "check_vat_number":
        return json.dumps({"valid": is_valid_vat_number(arguments["number"])})

    if name == "tax_rules_on":
        try:
            day = date.fromisoformat(arguments["date"])
        except ValueError as exc:
            raise ToolError("date must be YYYY-MM-DD") from exc
        rate, threshold = vat_rate_at(day), allocation_threshold_at(day)
        return json.dumps(
            {
                "vat_rate": None if rate is None else str(rate),
                "allocation_threshold_ils": None
                if threshold is None
                else str(threshold),
            }
        )

    if name == "check_amounts":
        subtotal = _decimal(arguments["subtotal"], "subtotal")
        rate = _decimal(arguments["vat_rate"], "vat_rate")
        vat = _decimal(arguments["vat_amount"], "vat_amount")
        total = _decimal(arguments["total"], "total")
        expected_vat = (subtotal * rate).quantize(Decimal("0.01"))
        return json.dumps(
            {
                "expected_vat_amount": str(expected_vat),
                "vat_amount_gap": str(vat - expected_vat),
                "expected_total": str(subtotal + vat),
                "total_gap": str(total - (subtotal + vat)),
            }
        )

    if name == "validate_corrections":
        corrections = [Correction(**c) for c in arguments["corrections"]]
        corrected = apply_corrections(document, corrections)
        issues = validate_business(corrected)
        return json.dumps(
            {"remaining_issues": [issue.model_dump(mode="json") for issue in issues]}
        )

    raise ToolError(f"Unknown tool: {name}")
