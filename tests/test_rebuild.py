"""Tests for the open/close session rebuild (src/rebuild.py)."""

import unittest
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from src import rebuild as R
from src.day_totals import accumulate_daily_totals

ET = ZoneInfo("America/New_York")
BASE = datetime(2026, 6, 18, 12, 0, 0, tzinfo=ET)
CUTOFF = datetime(2026, 12, 1, tzinfo=ET)


def t(sec):
    return BASE + timedelta(seconds=sec)


_next_id = [0]


def sess(app, a, b, **kw):
    _next_id[0] += 1
    d = {"id": _next_id[0], "app": app, "start_ts": t(a),
         "end_ts": t(b) if b is not None else None,
         "duration_seconds": (b - a) if b is not None else None}
    d.update(kw)
    return d


def ev(typ, app, sec):
    return {"type": typ, "value": app, "ts": t(sec)}


def plan(sessions, events, cutoff=CUTOFF):
    return R.plan_rebuild(sessions, events, ET, cutoff)


def reasons(p):
    return {s["id"]: r for s, r in p["archive"]}


class BuildPairsTests(unittest.TestCase):
    def test_pairs_and_orphans(self):
        events = [(t(0), "app_close"),            # orphan close
                  (t(10), "app_open"), (t(20), "app_close"),
                  (t(30), "app_open"), (t(40), "app_open"), (t(50), "app_close"),  # first open lost
                  (t(60), "app_open")]            # unclosed at end
        pairs, st = R.build_pairs(events, CUTOFF)
        self.assertEqual(pairs, [(t(10), t(20)), (t(40), t(50))])
        self.assertEqual(st["orphan_close"], 1)
        self.assertEqual(st["open_without_close"], 1)
        self.assertEqual(st["unclosed_at_end"], 1)

    def test_pair_longer_than_max_is_not_used(self):
        pairs, st = R.build_pairs([(t(0), "app_open"), (t(R.MAX_PAIR_S + 5), "app_close")], CUTOFF)
        self.assertEqual(pairs, [])
        self.assertEqual(st["too_long"], 1)

    def test_events_after_cutoff_ignored(self):
        pairs, _ = R.build_pairs([(t(0), "app_open"), (t(10), "app_close")], t(5))
        self.assertEqual(pairs, [])


class PlanRulesTests(unittest.TestCase):
    def test_exact_match_is_kept_and_not_duplicated(self):
        s = [sess("Telegram", 0, 100)]
        e = [ev("app_open", "Telegram", 0), ev("app_close", "Telegram", 100)]
        p = plan(s, e)
        self.assertEqual(p["archive"], [])
        self.assertEqual(p["insert"], [])

    def test_ghost_after_explicit_close_is_archived(self):
        # real use 0-100; close arrives late as a toggle at 105 -> a fake 2 hour session
        s = [sess("Telegram", 0, 98), sess("Telegram", 105, 105 + 7200)]
        e = [ev("app_open", "Telegram", 0), ev("app_close", "Telegram", 100)]
        p = plan(s, e)
        # the real 0-98 session is within tolerance of the 0-100 pair and stays
        self.assertEqual(reasons(p), {s[1]["id"]: "ghost_after_close"})
        self.assertEqual(p["insert"], [])

    def test_overlapping_but_not_exact_is_replaced_by_pair(self):
        s = [sess("WeChat", 0, 500)]
        e = [ev("app_open", "WeChat", 10), ev("app_close", "WeChat", 200)]
        p = plan(s, e)
        self.assertEqual(reasons(p), {s[0]["id"]: "replaced_by_openclose"})
        self.assertEqual(p["insert"][0]["duration_seconds"], 190)

    def test_long_session_without_any_open_close_support_is_archived(self):
        s = [sess("Telegram", 5000, 5000 + R.LONG_UNSUPPORTED_S + 60)]
        e = [ev("app_open", "Telegram", 0), ev("app_close", "Telegram", 20)]  # same local day
        p = plan(s, e)
        self.assertEqual(reasons(p), {s[0]["id"]: "long_unsupported"})

    def test_short_session_without_support_is_kept(self):
        s = [sess("Telegram", 5000, 5120)]
        e = [ev("app_open", "Telegram", 0), ev("app_close", "Telegram", 20)]
        self.assertEqual(plan(s, e)["archive"], [])

    def test_toggle_only_apps_and_uncovered_days_are_untouched(self):
        other_day = 3 * 86400
        s = [sess("Safari", 0, 90000),                       # toggle-only app, even if huge
             sess("Telegram", other_day, other_day + 90000)]  # Telegram day with no open/close
        e = [ev("app_open", "Telegram", 0), ev("app_close", "Telegram", 20)]
        p = plan(s, e)
        self.assertEqual(p["archive"], [])
        self.assertNotIn("Safari", p["per_app"])

    def test_open_session_and_recent_sessions_are_never_touched(self):
        s = [sess("Telegram", 0, None), sess("Telegram", 500, 600)]
        e = [ev("app_open", "Telegram", 0), ev("app_close", "Telegram", 20)]
        p = plan(s, e, cutoff=t(550))
        self.assertEqual(p["archive"], [])  # first is open, second ends after the cutoff

    def test_pair_with_no_session_is_inserted(self):
        s = [sess("Safari", 500, 600)]
        e = [ev("app_open", "小红书", 0), ev("app_close", "小红书", 60)]
        p = plan(s, e)
        self.assertEqual(len(p["insert"]), 1)
        self.assertEqual(p["insert"][0]["app"], "小红书")


class OverlapAndTotalsTests(unittest.TestCase):
    def test_inserted_pair_yields_to_other_apps_session(self):
        s = [sess("Safari", 50, 200)]
        e = [ev("app_open", "Telegram", 0), ev("app_close", "Telegram", 100)]
        p = plan(s, e)
        self.assertEqual([(r["start_ts"], r["end_ts"]) for r in p["insert"]], [(t(0), t(50))])
        self.assertEqual(R.find_overlaps(R.apply_plan_in_memory(s, p)), 0)

    def test_pair_fully_inside_other_session_is_dropped(self):
        s = [sess("Discord", 0, 4000)]
        e = [ev("app_open", "Telegram", 100), ev("app_close", "Telegram", 200)]
        p = plan(s, e)
        self.assertEqual(p["insert"], [])
        self.assertEqual(len(p["dropped"]), 1)

    def test_open_session_blocks_inserted_overlap(self):
        s = [sess("恋爱中", 50, None)]
        e = [ev("app_open", "GrokBot", 0), ev("app_close", "GrokBot", 100)]
        p = plan(s, e)
        self.assertEqual([(r["start_ts"], r["end_ts"]) for r in p["insert"]], [(t(0), t(50))])

    def test_rebuilt_day_never_exceeds_24h_and_has_no_overlaps(self):
        # a full day of back-to-back toggle sessions plus a 20h ghost that crosses midnight
        s, e = [], []
        cur = 0
        for i in range(200):
            s.append(sess("Safari" if i % 2 else "Telegram", cur, cur + 300))
            if i % 2 == 0:
                e += [ev("app_open", "Telegram", cur), ev("app_close", "Telegram", cur + 290)]
            cur += 300
        s.append(sess("Telegram", cur + 5, cur + 5 + 20 * 3600))  # late-close ghost
        e.append(ev("app_close", "Telegram", cur))
        p = plan(s, e)
        after = R.apply_plan_in_memory(s, p)
        self.assertEqual(R.find_overlaps(after), 0)
        now = t(10 * 86400)
        totals = accumulate_daily_totals(
            [x for x in after if x["end_ts"]], date(2026, 6, 17), date(2026, 6, 20), ET, now)
        for d, tot in totals.items():
            self.assertLessEqual(tot.total_seconds, 86400, d)
        # the ghost really is gone
        self.assertNotIn(s[-1]["id"], {x["id"] for x in after})

    def test_plan_leaves_input_ids_consistent(self):
        s = [sess("Telegram", 0, 98), sess("Telegram", 105, 400)]
        e = [ev("app_open", "Telegram", 0), ev("app_close", "Telegram", 100)]
        p = plan(s, e)
        ids = {x["id"] for x in s}
        self.assertTrue({x["id"] for x, _ in p["archive"]} <= ids)


if __name__ == "__main__":
    unittest.main()
