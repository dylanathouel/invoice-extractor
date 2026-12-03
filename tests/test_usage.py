"""Billing months for the cost ledger (ADR 0019)."""

from datetime import UTC, datetime

import pytest

from invoice_extractor.usage import month_bounds


def test_a_month_is_a_half_open_interval():
    assert month_bounds("2026-02") == (
        "2026-02",
        datetime(2026, 2, 1, tzinfo=UTC),
        datetime(2026, 3, 1, tzinfo=UTC),
    )


def test_december_ends_on_the_first_of_january():
    _, _, end = month_bounds("2026-12")

    assert end == datetime(2027, 1, 1, tzinfo=UTC)


def test_the_default_is_the_current_month():
    now = datetime(2026, 12, 3, 23, 59, tzinfo=UTC)

    assert month_bounds(now=now)[0] == "2026-12"


@pytest.mark.parametrize("month", ["2026-13", "2026-1", "26-12", "2026-12-01", ""])
def test_a_bad_month_is_refused(month):
    with pytest.raises(ValueError, match="YYYY-MM"):
        month_bounds(month)
