"""Apply / undo against a real Postgres. Set TEST_DATABASE_URL to run (skipped otherwise).

The target database is wiped, so only point it at a throwaway database.
"""

import os
import unittest
from datetime import datetime, timedelta, timezone

TEST_URL = os.environ.get("TEST_DATABASE_URL")

try:
    import psycopg2
    from src import db, rebuild_db
    HAVE = True
except Exception:
    HAVE = False


@unittest.skipUnless(TEST_URL and HAVE, "TEST_DATABASE_URL / psycopg2 not available")
class ApplyUndoTests(unittest.TestCase):
    def setUp(self):
        self._old = db.DATABASE_URL
        db.DATABASE_URL = TEST_URL
        conn = psycopg2.connect(TEST_URL)
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute("DROP TABLE IF EXISTS sessions, events, settings, sessions_toggle_backup CASCADE")
        db.init_db()
        base = datetime(2026, 6, 18, 16, 0, tzinfo=timezone.utc)
        self.base = base

        def ts(sec):
            return base + timedelta(seconds=sec)

        sessions = [("Telegram", 0, 98), ("Telegram", 105, 105 + 7200),  # real + late-close ghost
                    ("Safari", 8000, 8100)]
        for app, a, b in sessions:
            cur.execute("INSERT INTO sessions (app,start_ts,end_ts,duration_seconds,end_reason) "
                        "VALUES (%s,%s,%s,%s,'manual')", (app, ts(a), ts(b), b - a))
        for typ, sec in (("app_open", 0), ("app_close", 100)):
            cur.execute("INSERT INTO events (type,value,ts) VALUES (%s,'Telegram',%s)", (typ, ts(sec)))
        cur.execute("INSERT INTO events (type,value,ts) VALUES ('app_toggle','Telegram',%s)", (ts(105),))
        self.conn = conn

    def tearDown(self):
        self.conn.close()
        db.DATABASE_URL = self._old

    def _rows(self):
        cur = self.conn.cursor()
        cur.execute("SELECT id,app,start_ts,end_ts,duration_seconds,end_reason FROM sessions ORDER BY id")
        return cur.fetchall()

    def _events(self):
        cur = self.conn.cursor()
        cur.execute("SELECT id,type,value,ts FROM events ORDER BY id")
        return cur.fetchall()

    def test_dryrun_changes_nothing(self):
        before = self._rows()
        rebuild_db.run("dryrun")
        self.assertEqual(self._rows(), before)

    def test_apply_then_undo_restores_everything(self):
        before, events_before = self._rows(), self._events()
        report = rebuild_db.run("apply")
        self.assertEqual(report["sessions_archived"], 1)
        self.assertEqual(report["days_over_24h_after"], 0)
        after = self._rows()
        self.assertEqual(len(after), 2)  # ghost gone
        self.assertEqual(self._events(), events_before)  # raw events untouched
        self.assertIn("already applied", rebuild_db.run("apply").get("skipped", ""))
        undo = rebuild_db.run("undo")
        self.assertEqual(undo["restored_toggle_sessions"], 1)
        self.assertEqual(self._rows(), before)
        self.assertEqual(self._events(), events_before)


if __name__ == "__main__":
    unittest.main()
