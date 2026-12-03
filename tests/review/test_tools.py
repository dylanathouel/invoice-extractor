"""The agent's tools: deterministic Python the model calls."""

import json

import pytest

from invoice_extractor.review.models import Correction
from invoice_extractor.review.tools import TOOLS, ToolError, apply_corrections, run_tool


def call(name, document, **arguments):
    return json.loads(run_tool(name, arguments, document))


def test_every_tool_is_strict_with_a_closed_schema():
    """strict: the API guarantees the input matches the schema."""
    for tool in TOOLS:
        schema = tool["input_schema"]
        assert tool["strict"] is True
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(schema["properties"])


def test_check_vat_number(extracted_document):
    assert call("check_vat_number", extracted_document, number="515555555") == {
        "valid": True
    }
    assert call("check_vat_number", extracted_document, number="515555556") == {
        "valid": False
    }


def test_tax_rules_on_a_date(extracted_document):
    rules = call("tax_rules_on", extracted_document, date="2024-11-03")

    assert rules == {"vat_rate": "0.17", "allocation_threshold_ils": "25000"}


def test_tax_rules_before_the_tables(extracted_document):
    rules = call("tax_rules_on", extracted_document, date="2000-01-01")

    assert rules == {"vat_rate": None, "allocation_threshold_ils": None}


def test_tax_rules_rejects_a_bad_date(extracted_document):
    with pytest.raises(ToolError, match="YYYY-MM-DD"):
        run_tool("tax_rules_on", {"date": "03/11/2024"}, extracted_document)


def test_check_amounts_gives_exact_gaps(extracted_document):
    result = call(
        "check_amounts",
        extracted_document,
        subtotal="3,500.00",
        vat_rate="0.18",
        vat_amount="665.00",
        total="4165.00",
    )

    assert result == {
        "expected_vat_amount": "630.00",
        "vat_amount_gap": "35.00",
        "expected_total": "4165.00",
        "total_gap": "0.00",
    }


def test_check_amounts_rejects_text(extracted_document):
    with pytest.raises(ToolError, match="subtotal is not a number"):
        run_tool(
            "check_amounts",
            {"subtotal": "abc", "vat_rate": "0.18", "vat_amount": "1", "total": "1"},
            extracted_document,
        )


def test_validate_corrections_shows_what_would_remain(extracted_document):
    corrections = [{"field": "allocation_number", "value": None, "evidence": "-"}]

    result = call("validate_corrections", extracted_document, corrections=corrections)

    assert [i["code"] for i in result["remaining_issues"]] == [
        "missing_allocation_number"
    ]


def test_unknown_tool(extracted_document):
    with pytest.raises(ToolError, match="Unknown tool"):
        run_tool("delete_everything", {}, extracted_document)


def test_apply_corrections(extracted_document):
    corrected = apply_corrections(
        extracted_document,
        [Correction(field="total", value="14160.50", evidence="14,160.50")],
    )

    assert str(corrected.total) == "14160.50"
    assert extracted_document.total != corrected.total  # the original is untouched


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [("totl", "1", "Unknown field"), ("total", "a lot", "Invalid corrected value")],
)
def test_apply_corrections_rejects_bad_input(extracted_document, field, value, message):
    with pytest.raises(ToolError, match=message):
        apply_corrections(
            extracted_document, [Correction(field=field, value=value, evidence="x")]
        )
