"""App-name aliases: GrokBot / 'Grok Bot' -> 恋爱中."""

import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock
from zoneinfo import ZoneInfo

from src.aliases import APP_ALIASES, aliased_original, canonical_app_name, normalize_app_name
from src import rebuild as R

ET = ZoneInfo("America/New_York")
BASE = datetime(2026, 12, 5, 10, 0, 0, tzinfo=ET)
CUTOFF = datetime(2026, 12, 5, 18, 0, 0, tzinfo=ET)


def t(sec):
    return BASE + timedelta(seconds=sec)


_next_id = [1000]


def sess(app, a, b, **kw):
    _next_id[0] += 1
    d = {"id": _next_id[0], "app": app, "start_ts": t(a),
         "end_ts": t(b) if b is not None else None,
         "duration_seconds": (b - a) if b is not None else None}
    d.update(kw)
    return d


def ev(typ, app, sec):
    return {"type": typ, "value": app, "ts": t(sec)}


class CanonicalNameTests(unittest.TestCase):
    def test_known_aliases(self):
        self.assertEqual(canonical_app_name("GrokBot"), "恋爱中")
        self.assertEqual(canonical_app_name("Grok Bot"), "恋爱中")
        self.assertEqual(canonical_app_name("  Grok   Bot  "), "恋爱中")
        self.assertEqual(canonical_app_name("grokbot"), "恋爱中")

    def test_canonical_and_unrelated_unchanged(self):
        self.assertEqual(canonical_app_name("恋爱中"), "恋爱中")
        self.assertEqual(canonical_app_name("Telegram"), "Telegram")
        # Historical display name, not confirmed as the same app.
        self.assertEqual(canonical_app_name("Grok"), "Grok")

    def test_empty_and_original(self):
        self.assertEqual(canonical_app_name(""), "")
        self.assertEqual(canonical_app_name(None), "")
        self.assertEqual(aliased_original("GrokBot"), "GrokBot")
        self.assertEqual(aliased_original("恋爱中"), None)
        self.assertEqual(normalize_app_name("  Grok   Bot  "), "Grok Bot")


class RebuildWithAliasTests(unittest.TestCase):
    def test_grokbot_open_close_matches_love_session(self):
        s = [sess("恋爱中", 12 * 60, 12 * 60 + 70)]  # 10:12–10:13:10
        e = [ev("app_open", "GrokBot", 12 * 60), ev("app_close", "GrokBot", 12 * 60 + 70)]
        p = R.plan_rebuild(s, e, ET, CUTOFF, canonical_name=canonical_app_name,
                           scope_mode="from_first_oc", only_apps={"恋爱中"})
        self.assertEqual(p["archive"], [])
        self.assertEqual(p["insert"], [])
        self.assertEqual(p["per_app"]["恋爱中"]["counts"].get("kept_exact"), 1)
        self.assertNotIn("GrokBot", p["per_app"])

    def test_from_first_oc_leaves_morning_sessions_alone(self):
        # A 40-minute toggle session before open/close was set up, plus an
        # exact afternoon pair. Day-scope would archive the morning one.
        morning = sess("恋爱中", -3 * 3600, -3 * 3600 + 40 * 60)
        afternoon = sess("恋爱中", 12 * 60, 12 * 60 + 70)
        e = [ev("app_open", "GrokBot", 12 * 60), ev("app_close", "Grok Bot", 12 * 60 + 70)]
        p_day = R.plan_rebuild([morning, afternoon], e, ET, CUTOFF,
                               canonical_name=canonical_app_name, scope_mode="oc_days")
        self.assertEqual(p_day["archive"][0][0]["id"], morning["id"])
        self.assertEqual(p_day["archive"][0][1], "long_unsupported")

        p = R.plan_rebuild([morning, afternoon], e, ET, CUTOFF,
                           canonical_name=canonical_app_name,
                           scope_mode="from_first_oc", only_apps={"恋爱中"})
        self.assertEqual(p["archive"], [])
        self.assertEqual(p["per_app"]["恋爱中"]["counts"].get("kept_exact"), 1)
        self.assertEqual(p["per_app"]["恋爱中"]["in_scope_sessions"], 1)

    def test_only_apps_does_not_touch_telegram(self):
        s = [sess("Telegram", 0, 500)]
        e = [ev("app_open", "Telegram", 10), ev("app_close", "Telegram", 200),
             ev("app_open", "GrokBot", 12 * 60), ev("app_close", "GrokBot", 12 * 60 + 70)]
        p = R.plan_rebuild(s, e, ET, CUTOFF, canonical_name=canonical_app_name,
                           scope_mode="from_first_oc", only_apps={"恋爱中"})
        self.assertEqual(p["archive"], [])
        self.assertNotIn("Telegram", p["per_app"])


class ClassifyRenameTests(unittest.TestCase):
    def test_gap_sessions_are_renamed_overlaps_are_not(self):
        from src.aliases import classify_alias_sessions
        day = datetime(2026, 12, 2, 3, 45, tzinfo=ET)
        gb = {"id": 1, "app": "GrokBot",
              "start_ts": day, "end_ts": day + timedelta(seconds=12)}
        love = {"id": 2, "app": "恋爱中",
                "start_ts": day + timedelta(minutes=20),
                "end_ts": day + timedelta(minutes=25)}
        overlap_gb = {"id": 3, "app": "GrokBot",
                      "start_ts": day + timedelta(minutes=21),
                      "end_ts": day + timedelta(minutes=22)}
        rename, overlapping, skipped = classify_alias_sessions([gb, love, overlap_gb])
        self.assertEqual([s["id"] for s in rename], [1])
        self.assertEqual([item["session"]["id"] for item in overlapping], [3])
        self.assertEqual(skipped, [])


try:
    import psycopg2  # noqa: F401
    from src import models as _models
    HAVE_MODELS = True
except Exception:
    HAVE_MODELS = False


@unittest.skipUnless(HAVE_MODELS, "psycopg2 / models not available")
class HandleToggleAliasTests(unittest.TestCase):
    def test_toggle_uses_canonical_session_and_raw_event(self):
        from src import models
        models._toggle_log.clear()
        created = {}

        def fake_create(app, original_app=None):
            created.update(app=app, original_app=original_app)
            return {"id": 99, "app": app}

        with mock.patch("src.models.db") as db, \
             mock.patch("src.models.auto_close_stale_sessions"):
            db.get_active_session.return_value = None
            db.get_last_closed_session_for_app.return_value = None
            db.create_session.side_effect = fake_create
            db.insert_event.return_value = {"id": 1, "ts": "x"}
            result = models.handle_toggle("GrokBot")
        self.assertEqual(result["action"], "opened")
        self.assertEqual(result["app"], "恋爱中")
        self.assertEqual(result["raw_app"], "GrokBot")
        self.assertEqual(created, {"app": "恋爱中", "original_app": "GrokBot"})
        db.insert_event.assert_called_with("app_toggle", value="GrokBot")
        models._toggle_log.clear()


if __name__ == "__main__":
    unittest.main()
