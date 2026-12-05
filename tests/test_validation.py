"""Input validation for day/month/compare queries."""

import unittest

from src.dates import InvalidDateError, parse_iso_date, parse_year_month


class ParseIsoDateTests(unittest.TestCase):
    def test_valid_date(self):
        self.assertEqual(parse_iso_date("2026-12-04").isoformat(), "2026-12-04")

    def test_rejects_garbage(self):
        with self.assertRaises(InvalidDateError):
            parse_iso_date("not-a-date")

    def test_rejects_impossible_calendar_day(self):
        with self.assertRaises(InvalidDateError):
            parse_iso_date("2026-13-40")

    def test_rejects_empty(self):
        with self.assertRaises(InvalidDateError):
            parse_iso_date("")


class ParseYearMonthTests(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(parse_year_month(2026, 12), (2026, 12))

    def test_rejects_month_13(self):
        with self.assertRaises(InvalidDateError):
            parse_year_month(2026, 13)

    def test_rejects_month_zero(self):
        with self.assertRaises(InvalidDateError):
            parse_year_month(2026, 0)

    def test_rejects_non_numeric(self):
        with self.assertRaises(InvalidDateError):
            parse_year_month("twenty", "twelve")


if __name__ == "__main__":
    unittest.main()


from datetime import datetime, timedelta

from src.dates import has_nearby_timestamp


class NearbyTimestampTests(unittest.TestCase):
    def test_finds_match_within_two_seconds(self):
        t0 = datetime(2026, 8, 2, 11, 36, 32)
        times = [t0, t0 + timedelta(seconds=5)]
        self.assertTrue(has_nearby_timestamp(t0 + timedelta(seconds=1), times))

    def test_rejects_farther_than_window(self):
        t0 = datetime(2026, 8, 2, 11, 36, 32)
        times = [t0]
        self.assertFalse(has_nearby_timestamp(t0 + timedelta(seconds=2), times))

    def test_empty(self):
        self.assertFalse(has_nearby_timestamp(datetime(2026, 1, 1), []))
