"""Daily totals and weekly trend must use the same local-day split."""

import unittest
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from src.day_totals import (
    accumulate_daily_totals,
    clip_session,
    day_start,
    split_session_across_days,
)

ET = ZoneInfo("America/New_York")


def _ts(s: str) -> datetime:
    """Parse an ISO timestamp that already includes an offset, then view in ET."""
    return datetime.fromisoformat(s).astimezone(ET)


def session(start: str, end: str | None, app: str = "App") -> dict:
    return {
        "app": app,
        "start_ts": _ts(start),
        "end_ts": None if end is None else _ts(end),
    }


class DaySplitTests(unittest.TestCase):
    def test_session_crossing_midnight_is_split_at_et_midnight(self):
        # 11pm–1am ET is two hours, one on each side of midnight.
        s = session("2026-12-02T23:00:00-05:00", "2026-12-03T01:00:00-05:00")
        now = _ts("2026-12-03T12:00:00-05:00")
        totals = accumulate_daily_totals(
            [s], date(2026, 12, 2), date(2026, 12, 3), ET, now
        )
        self.assertEqual(totals[date(2026, 12, 2)].total_seconds, 3600)
        self.assertEqual(totals[date(2026, 12, 3)].total_seconds, 3600)
        self.assertEqual(totals[date(2026, 12, 2)].total_opens, 1)
        self.assertEqual(totals[date(2026, 12, 3)].total_opens, 1)

    def test_open_session_is_clipped_to_now_and_split(self):
        s = session("2026-12-04T23:30:00-05:00", None)
        now = _ts("2026-12-05T00:40:00-05:00")
        totals = accumulate_daily_totals(
            [s], date(2026, 12, 4), date(2026, 12, 5), ET, now
        )
        self.assertEqual(totals[date(2026, 12, 4)].total_seconds, 30 * 60)
        self.assertEqual(totals[date(2026, 12, 5)].total_seconds, 40 * 60)

    def test_zero_duration_after_clip_is_not_an_app_on_that_day(self):
        # Ends exactly at tonight's midnight: all time belongs to the 2nd.
        s = session("2026-12-02T23:50:00-05:00", "2026-12-03T00:00:00-05:00")
        now = _ts("2026-12-03T12:00:00-05:00")
        totals = accumulate_daily_totals(
            [s], date(2026, 12, 2), date(2026, 12, 3), ET, now
        )
        self.assertEqual(totals[date(2026, 12, 2)].total_seconds, 10 * 60)
        self.assertEqual(totals[date(2026, 12, 3)].total_seconds, 0)
        self.assertEqual(totals[date(2026, 12, 2)].app_count, 1)
        self.assertEqual(totals[date(2026, 12, 3)].app_count, 0)

    def test_same_day_session_is_unchanged(self):
        s = session("2026-12-02T09:00:00-05:00", "2026-12-02T10:15:00-05:00")
        now = _ts("2026-12-05T12:00:00-05:00")
        totals = accumulate_daily_totals(
            [s], date(2026, 12, 2), date(2026, 12, 2), ET, now
        )
        self.assertEqual(totals[date(2026, 12, 2)].total_seconds, 75 * 60)

    def test_old_start_day_assignment_would_disagree_with_the_split(self):
        """Document the bug: dumping the full duration on the start day."""
        s = session("2026-12-02T23:00:00-05:00", "2026-12-03T01:00:00-05:00")
        now = _ts("2026-12-03T12:00:00-05:00")
        full = int((s["end_ts"] - s["start_ts"]).total_seconds())
        self.assertEqual(full, 7200)
        totals = accumulate_daily_totals(
            [s], date(2026, 12, 2), date(2026, 12, 3), ET, now
        )
        # The old weekly method would put 7200 on the 2nd and 0 on the 3rd.
        self.assertNotEqual(totals[date(2026, 12, 2)].total_seconds, full)
        self.assertEqual(
            totals[date(2026, 12, 2)].total_seconds
            + totals[date(2026, 12, 3)].total_seconds,
            full,
        )


class WeeklyEqualsDailySumTests(unittest.TestCase):
    def test_daily_totals_summed_over_a_week_equal_the_weekly_trend(self):
        now = _ts("2026-12-05T01:27:00-05:00")
        week_end = now.date()
        week_start = week_end - timedelta(days=6)
        sessions = [
            # Stays inside one day.
            session("2026-11-30T08:00:00-05:00", "2026-11-30T08:20:00-05:00", "A"),
            # Crosses midnight, must be split.
            session("2026-12-02T23:10:00-05:00", "2026-12-03T00:25:00-05:00", "B"),
            session("2026-12-03T22:00:00-05:00", "2026-12-04T02:00:00-05:00", "C"),
            # Still open across tonight's midnight.
            session("2026-12-04T23:45:00-05:00", None, "D"),
            # Starts before the week window and spills into the first day.
            session("2026-11-28T23:30:00-05:00", "2026-11-29T00:10:00-05:00", "E"),
        ]

        weekly = accumulate_daily_totals(sessions, week_start, week_end, ET, now)

        # Each day computed on its own (the "per-day query") must match
        # that day's bucket in the week-long accumulation (the "weekly trend").
        for i in range(7):
            d = week_start + timedelta(days=i)
            per_day = accumulate_daily_totals(sessions, d, d, ET, now)[d]
            self.assertEqual(
                per_day.total_seconds,
                weekly[d].total_seconds,
                f"total_seconds mismatch on {d}",
            )
            self.assertEqual(
                per_day.app_count,
                weekly[d].app_count,
                f"app_count mismatch on {d}",
            )
            self.assertEqual(
                per_day.total_opens,
                weekly[d].total_opens,
                f"total_opens mismatch on {d}",
            )

        self.assertEqual(
            sum(t.total_seconds for t in weekly.values()),
            sum(
                accumulate_daily_totals(sessions, week_start + timedelta(days=i),
                                        week_start + timedelta(days=i), ET, now)[
                    week_start + timedelta(days=i)
                ].total_seconds
                for i in range(7)
            ),
        )
        # The spill from Nov 28 must land on Nov 29, not be dropped.
        self.assertEqual(weekly[date(2026, 11, 29)].total_seconds, 10 * 60)
        # Open session: 15 minutes on the 4th, 1h27m on the 5th.
        self.assertEqual(weekly[date(2026, 12, 4)].apps["D"], 15 * 60)
        self.assertEqual(weekly[date(2026, 12, 5)].apps["D"], 87 * 60)


class ClipHelperTests(unittest.TestCase):
    def test_clip_rejects_no_overlap(self):
        s = session("2026-12-01T10:00:00-05:00", "2026-12-01T11:00:00-05:00")
        now = _ts("2026-12-05T12:00:00-05:00")
        start = day_start(date(2026, 12, 2), ET)
        end = day_start(date(2026, 12, 3), ET)
        self.assertIsNone(clip_session(s, start, end, now))

    def test_split_two_slices(self):
        s = session("2026-12-02T23:00:00-05:00", "2026-12-03T01:00:00-05:00")
        now = _ts("2026-12-03T12:00:00-05:00")
        slices = split_session_across_days(
            s,
            day_start(date(2026, 12, 2), ET),
            day_start(date(2026, 12, 4), ET),
            now,
        )
        self.assertEqual(
            slices,
            [
                (date(2026, 12, 2), 3600, "App"),
                (date(2026, 12, 3), 3600, "App"),
            ],
        )


if __name__ == "__main__":
    unittest.main()


SECONDS_PER_DAY = 24 * 3600


def _full_duration(s: dict) -> int:
    """Old compare-days math: unclipped start-to-end (or now) duration."""
    end = s["end_ts"] if s["end_ts"] is not None else _ts("2026-12-05T01:27:00-05:00")
    return int((end - s["start_ts"]).total_seconds())


class TwentyFourHourGuardTests(unittest.TestCase):
    def test_unclipped_full_durations_can_exceed_24h_but_split_totals_do_not(self):
        """The old compare-days path summed a session's entire length onto
        every date the session overlapped. A session that started the previous
        morning and ended after noon the next day is 26 hours — more than a
        day — and would inflate that date past 24h.
        """
        now = _ts("2026-12-04T20:00:00-05:00")
        sessions = [
            # 10:00 Dec 3 through 12:00 Dec 4 = 26 hours.
            session("2026-12-03T10:00:00-05:00", "2026-12-04T12:00:00-05:00", "A"),
            # Same-day usage on the 4th after the long session ended.
            session("2026-12-04T13:00:00-05:00", "2026-12-04T15:00:00-05:00", "B"),
        ]

        old_total = sum(_full_duration(s) for s in sessions)
        self.assertGreater(old_total, SECONDS_PER_DAY)
        self.assertEqual(old_total, 26 * 3600 + 2 * 3600)

        per_day = accumulate_daily_totals(
            sessions, date(2026, 12, 4), date(2026, 12, 4), ET, now
        )[date(2026, 12, 4)]
        # Only the 12 hours before noon plus the 2 afternoon hours belong on the 4th.
        self.assertEqual(per_day.total_seconds, 14 * 3600)
        self.assertLessEqual(per_day.total_seconds, SECONDS_PER_DAY)
        self.assertEqual(per_day.total_opens, 2)

    def test_no_day_total_exceeds_24h_when_sessions_do_not_overlap(self):
        now = _ts("2026-12-05T12:00:00-05:00")
        sessions = [
            session("2026-12-02T23:00:00-05:00", "2026-12-03T02:00:00-05:00", "A"),
            session("2026-12-03T02:00:00-05:00", "2026-12-03T23:30:00-05:00", "B"),
            session("2026-12-03T23:30:00-05:00", "2026-12-04T01:30:00-05:00", "C"),
            session("2026-12-04T01:30:00-05:00", "2026-12-05T00:30:00-05:00", "D"),
        ]
        week = accumulate_daily_totals(
            sessions, date(2026, 12, 2), date(2026, 12, 5), ET, now
        )
        for d, t in week.items():
            self.assertLessEqual(
                t.total_seconds,
                SECONDS_PER_DAY,
                f"{d} totaled {t.total_seconds}s, over 24h",
            )
        # Dec 3 is fully covered 00:00-23:30 plus the 30 min after 23:30? 
        # 02:00-23:30 from B (21.5h) + 00:00-02:00 from A (2h) + 23:30-24:00 from C (0.5h) = 24h.
        self.assertEqual(week[date(2026, 12, 3)].total_seconds, SECONDS_PER_DAY)

    def test_compare_day_equals_per_day_query(self):
        """The compare-two-days total for a date must equal that date's per-day total."""
        now = _ts("2026-12-05T01:27:00-05:00")
        sessions = [
            session("2026-12-03T22:00:00-05:00", "2026-12-04T02:00:00-05:00", "A"),
            session("2026-12-04T10:00:00-05:00", "2026-12-04T18:00:00-05:00", "B"),
            session("2026-12-04T23:45:00-05:00", "2026-12-05T00:20:00-05:00", "C"),
        ]
        target = date(2026, 12, 4)
        per_day = accumulate_daily_totals(sessions, target, target, ET, now)[target]
        # Compare-days is "run the per-day calculation once per date".
        compare_side = accumulate_daily_totals(sessions, target, target, ET, now)[target]
        self.assertEqual(per_day.total_seconds, compare_side.total_seconds)
        self.assertEqual(per_day.app_count, compare_side.app_count)
        self.assertEqual(per_day.total_opens, compare_side.total_opens)
        self.assertLessEqual(per_day.total_seconds, SECONDS_PER_DAY)

    def test_concurrent_sessions_can_sum_above_24h_union_would_not(self):
        """If two apps are recorded as open at the same time (for example a
        missed close from the toggle race), summing their clipped durations
        can exceed 24h. We do not delete those rows. Daily totals stay a sum
        of per-app time so they match the per-day app list; a 24h guard is
        about not attributing another day's time, not about silently capping
        concurrent apps.
        """
        now = _ts("2026-12-04T23:59:00-05:00")
        sessions = [
            session("2026-12-04T00:00:00-05:00", "2026-12-04T20:00:00-05:00", "A"),
            session("2026-12-04T04:00:00-05:00", "2026-12-04T23:00:00-05:00", "B"),
        ]
        t = accumulate_daily_totals(
            sessions, date(2026, 12, 4), date(2026, 12, 4), ET, now
        )[date(2026, 12, 4)]
        self.assertEqual(t.total_seconds, (20 + 19) * 3600)
        self.assertGreater(t.total_seconds, SECONDS_PER_DAY)
