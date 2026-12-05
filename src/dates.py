"""Date and month input parsing."""

from datetime import date, datetime


class InvalidDateError(ValueError):
    """User-facing date/month input error."""


def parse_iso_date(date_str: str) -> date:
    """Parse a YYYY-MM-DD string or raise InvalidDateError."""
    try:
        return datetime.strptime(date_str, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise InvalidDateError(f"Invalid date {date_str!r}; expected YYYY-MM-DD")


def parse_year_month(year, month) -> tuple[int, int]:
    """Parse a calendar year and month or raise InvalidDateError."""
    try:
        y = int(year)
        m = int(month)
    except (TypeError, ValueError):
        raise InvalidDateError("Invalid year/month; expected numbers, month 1-12")
    if m < 1 or m > 12:
        raise InvalidDateError(f"Invalid month {month}; expected 1-12")
    return y, m
