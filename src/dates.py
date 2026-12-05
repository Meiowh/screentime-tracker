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


def has_nearby_timestamp(ts, sorted_ts, window_seconds: float = 2.0) -> bool:
    """True if a timestamp in the already-sorted list is within window_seconds of ts."""
    if ts is None or not sorted_ts:
        return False
    lo, hi = 0, len(sorted_ts)
    while lo < hi:
        mid = (lo + hi) // 2
        if sorted_ts[mid] < ts:
            lo = mid + 1
        else:
            hi = mid
    for idx in (lo, lo - 1):
        if 0 <= idx < len(sorted_ts):
            if abs((sorted_ts[idx] - ts).total_seconds()) < window_seconds:
                return True
    return False
