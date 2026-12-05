"""Apply / undo the GrokBot -> 恋爱中 merge against a real Postgres.

Set TEST_DATABASE_URL to run (skipped otherwise). The target database is wiped.
"""

import os
import unittest
from datetime import datetime, timedelta, timezone

TEST_URL = os.environ.get("TEST_DATABASE_URL")

try:
    import psycopg2
    from src import alias_merge, db
    HAVE = True
except Exception:
    HAVE = False


@unittest.skipUnless(TEST_URL and HAVE, "TEST_DATABASE_URL / psycopg2 not available")
class AliasMergeApplyUndoTests(unittest.TestCase):
    def setUp(self):
        self._old = db.DATABASE_URL
        db.DATABASE_URL = TEST_URL
        conn = psycopg2.connect(TEST_URL)
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute("DROP TABLE IF EXISTS sessions, events, settings, sessions_toggle_backup, sessions_alias_backup CASCADE")
        db.init_db()
        # Morning 恋爱中 session (40 min, no open/close yet) plus an afternoon
        # session that already matches a GrokBot open/close pair, plus a
        # hand-corrected GrokBot session the previous day that does not overlap.
        day = datetime(2026, 12, 5, 15, 0, tzinfo=timezone.utc)  # 10:00 ET
        prev = datetime(2026, 12, 2, 8, 45, tzinfo=timezone.utc)

        def ins_s(app, start, end, reason="manual"):
            cur.execute(
                "INSERT INTO sessions (app,start_ts,end_ts,duration_seconds,end_reason) "
                "VALUES (%s,%s,%s,%s,%s) RETURNING id",
                (app, start, end, int((end - start).total_seconds()), reason),
            )
            return cur.fetchone()[0]

        self.morning = ins_s("恋爱中", day - timedelta(hours=3), day - timedelta(hours=3) + timedelta(minutes=40))
        self.afternoon = ins_s("恋爱中", day + timedelta(minutes=12), day + timedelta(minutes=13, seconds=10))
        self.gb = ins_s("GrokBot", prev, prev + timedelta(seconds=12), "corrected")
        for typ, ts in (("app_open", day + timedelta(minutes=12)),
                        ("app_close", day + timedelta(minutes=13, seconds=10))):
            cur.execute("INSERT INTO events (type,value,ts) VALUES (%s,'GrokBot',%s)", (typ, ts))
        self.conn = conn
        self.ids_before = self._ids()
        self.events_before = self._events()

    def tearDown(self):
        self.conn.close()
        db.DATABASE_URL = self._old

    def _rows(self):
        cur = self.conn.cursor()
        cur.execute("SELECT id,app,start_ts,end_ts,duration_seconds,end_reason,original_app FROM sessions ORDER BY id")
        return cur.fetchall()

    def _ids(self):
        return [r[0] for r in self._rows()]

    def _events(self):
        cur = self.conn.cursor()
        cur.execute("SELECT id,type,value,ts FROM events ORDER BY id")
        return cur.fetchall()

    def test_dryrun_changes_nothing_apply_renames_and_undo_restores(self):
        before = self._rows()
        report = alias_merge.run("dryrun")
        self.assertEqual(self._rows(), before)
        self.assertEqual(report["renamed_session_ids"], [self.gb])
        self.assertEqual(report["rebuild"]["kept_exact"], 1)
        self.assertEqual(report["rebuild"]["archived"], 0)
        self.assertEqual(report["overlaps_after"], 0)
        self.assertEqual(report["days_over_24h_after"], 0)
        # Morning session must not be archived
        self.assertEqual(report["rebuild"]["archived_by_reason"]["long_unsupported"], 0)

        applied = alias_merge.run("apply")
        rows = {r[0]: r for r in self._rows()}
        self.assertEqual(rows[self.gb][1], "恋爱中")
        self.assertEqual(rows[self.gb][6], "GrokBot")  # original_app
        self.assertEqual(rows[self.morning][1], "恋爱中")
        self.assertEqual(self._events(), self.events_before)
        self.assertIn("already applied", alias_merge.run("apply").get("skipped", ""))

        undo = alias_merge.run("undo")
        self.assertEqual(undo["restored_renames"], 1)
        rows = {r[0]: r for r in self._rows()}
        self.assertEqual(rows[self.gb][1], "GrokBot")
        self.assertEqual(self._events(), self.events_before)
        self.assertEqual(self._ids(), self.ids_before)


if __name__ == "__main__":
    unittest.main()
