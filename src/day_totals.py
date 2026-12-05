"""Shared day-bucket math for screen time.

Every daily total in the app (today, a specific date, weekly trend, month
overview, compare-days) should go through this module so they cannot drift
apart. Sessions are clipped to the local timezone's midnight boundaries and
split when they cross midnight. Open sessions run until `now`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo


def as_local(dt: datetime, tz: ZoneInfo) -> datetime:
    """Convert a datetime to `tz`. Naive values are assumed to be UTC."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(tz)


def day_start(d: date, tz: ZoneInfo) -> datetime:
    """Local midnight at the start of `d`."""
    return datetime(d.year, d.month, d.day, tzinfo=tz)


def clip_session(
    session: dict,
    window_start: datetime,
    window_end: datetime,
    now: datetime,
) -> tuple[datetime, datetime] | None:
    """Clip a session to [window_start, window_end) and no later than `now`.

    Returns (start, end) in the window's timezone, or None if there is no
    overlap.
    """
    tz = window_start.tzinfo
    start = as_local(session["start_ts"], tz)  # type: ignore[arg-type]
    if session.get("end_ts") is None:
        end = as_local(now, tz)  # type: ignore[arg-type]
    else:
        end = as_local(session["end_ts"], tz)  # type: ignore[arg-type]
        # A clock-skewed end in the future should not invent extra time.
        end = min(end, as_local(now, tz))  # type: ignore[arg-type]

    start = max(start, window_start)
    end = min(end, window_end)
    if end <= start:
        return None
    return start, end


def split_session_across_days(
    session: dict,
    window_start: datetime,
    window_end: datetime,
    now: datetime,
) -> list[tuple[date, int, str]]:
    """Split one session into (local_date, seconds, app) slices inside the window."""
    clipped = clip_session(session, window_start, window_end, now)
    if clipped is None:
        return []
    start, end = clipped
    app = session.get("app") or ""
    slices: list[tuple[date, int, str]] = []
    current = start
    while current < end:
        next_midnight = day_start(current.date() + timedelta(days=1), current.tzinfo)  # type: ignore[arg-type]
        slot_end = min(next_midnight, end)
        secs = int((slot_end - current).total_seconds())
        if secs > 0:
            slices.append((current.date(), secs, app))
        current = slot_end
    return slices


@dataclass
class DayTotal:
    total_seconds: int = 0
    total_opens: int = 0
    apps: dict[str, int] = field(default_factory=dict)

    @property
    def app_count(self) -> int:
        """Apps with any positive time on this day."""
        return sum(1 for secs in self.apps.values() if secs > 0)


def accumulate_daily_totals(
    sessions: list[dict],
    start_date: date,
    end_date: date,
    tz: ZoneInfo,
    now: datetime,
) -> dict[date, DayTotal]:
    """Bucket clipped session time into local dates from start_date to end_date inclusive.

    `end_date` is included. The open end of the window is midnight at the
    start of the following day, further clipped by `now`.
    A session that overlaps a day counts as one open on that day, even if it
    started on a previous day.
    """
    if end_date < start_date:
        raise ValueError("end_date must be on or after start_date")

    window_start = day_start(start_date, tz)
    window_end = day_start(end_date + timedelta(days=1), tz)
    now = as_local(now, tz)

    totals = {
        start_date + timedelta(days=i): DayTotal()
        for i in range((end_date - start_date).days + 1)
    }

    for session in sessions:
        # One open per session per day it actually occupies.
        days_counted: set[date] = set()
        for day, secs, app in split_session_across_days(session, window_start, window_end, now):
            if day not in totals or secs <= 0:
                continue
            totals[day].total_seconds += secs
            totals[day].apps[app] = totals[day].apps.get(app, 0) + secs
            if day not in days_counted:
                totals[day].total_opens += 1
                days_counted.add(day)

    return totals
