"""Usage periods for the LLM cost ledger (ADR 0019).

The ledger is reported per calendar month, in UTC: what a monthly invoice
to a tenant would show.
"""

import re
from datetime import UTC, datetime

MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"  # YYYY-MM


def month_bounds(
    month: str | None = None, *, now: datetime | None = None
) -> tuple[str, datetime, datetime]:
    """The month ("2026-12"), its first instant, and the first of the next one.

    Half-open interval [start, end): `created_at < end` never counts the
    first instant of the next month twice, and needs no "23:59:59.999".
    Default: the current month.
    """
    if month is None:
        now = now or datetime.now(UTC)
        year, number = now.year, now.month
    else:
        if not re.match(MONTH_PATTERN, month):
            raise ValueError(f"Expected a month as YYYY-MM, got {month!r}")
        year, number = int(month[:4]), int(month[5:])
    start = datetime(year, number, 1, tzinfo=UTC)
    end = datetime(year + number // 12, number % 12 + 1, 1, tzinfo=UTC)
    return f"{year:04d}-{number:02d}", start, end
