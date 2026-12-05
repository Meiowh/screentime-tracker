"""Merge GrokBot / 'Grok Bot' into 恋爱中, then rebuild today's 恋爱中 sessions.

Modes (run from main.py when env MERGE_APP_ALIASES is set):
  dryrun - compute and store a report, change nothing
  apply  - rename non-overlapping alias sessions to 恋爱中 (original name kept
           on sessions.original_app and in sessions_alias_backup), then apply
           the open/close rebuild to 恋爱中 using from_first_oc scope so
           toggle sessions from before open/close started today are left alone.
           Refuses to run twice.
  undo   - restore renamed sessions and undo this merge's rebuild inserts.
Raw events are never modified or deleted.
"""

import json
from datetime import date, datetime, timedelta, timezone

import psycopg2.extras

from src import aliases, db, rebuild
from src.aliases import classify_alias_sessions
from src.config import get_current_timezone
from src.day_totals import accumulate_daily_totals
from src.rebuild_db import _daily, _load, _set, _get, _connect

CANON = "恋爱中"
RENAME_SOURCE = "alias_merge"
REBUILD_SOURCE = "alias_oc_rebuild"
END_REASON = "openclose"
APPLIED_KEY = "alias_merge_applied"
REPORT_KEY = "alias_merge_report"
DRYRUN_KEY = "alias_merge_dryrun"
UNDO_KEY = "alias_merge_undo"

SCHEMA_SQL = """
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS source TEXT;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS original_app TEXT;
CREATE TABLE IF NOT EXISTS sessions_alias_backup (
    id INTEGER PRIMARY KEY,
    app TEXT NOT NULL,
    start_ts TIMESTAMPTZ NOT NULL,
    end_ts TIMESTAMPTZ,
    duration_seconds INTEGER,
    end_reason TEXT,
    created_at TIMESTAMPTZ,
    source TEXT,
    original_app TEXT,
    action TEXT NOT NULL,
    archived_at TIMESTAMPTZ DEFAULT NOW(),
    restored_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS sessions_toggle_backup (
    id INTEGER PRIMARY KEY,
    app TEXT NOT NULL,
    start_ts TIMESTAMPTZ NOT NULL,
    end_ts TIMESTAMPTZ,
    duration_seconds INTEGER,
    end_reason TEXT,
    created_at TIMESTAMPTZ,
    archived_at TIMESTAMPTZ DEFAULT NOW(),
    archive_reason TEXT,
    restored_at TIMESTAMPTZ
);
"""



def _apply_renames_in_memory(sessions, rename_ids):
    out = []
    for s in sessions:
        row = dict(s)
        if row["id"] in rename_ids:
            row["original_app"] = row.get("original_app") or row["app"]
            row["app"] = CANON
        out.append(row)
    return out


def _day_app_seconds(sessions, day, app, tz, now):
    totals = accumulate_daily_totals(sessions, day, day, tz, now)
    t = totals.get(day)
    if not t:
        return 0, 0
    return t.total_seconds, t.apps.get(app, 0)


def build_report(sessions, rename, overlapping, skipped_open, plan, tz, now):
    rename_ids = {s["id"] for s in rename}
    after_rename = _apply_renames_in_memory(sessions, rename_ids)
    after = rebuild.apply_plan_in_memory(after_rename, plan)
    today = now.astimezone(tz).date()
    day_12_2 = date(2026, 12, 2)

    def pack(day):
        b_tot, b_app = _day_app_seconds(sessions, day, CANON, tz, now)
        a_tot, a_app = _day_app_seconds(after, day, CANON, tz, now)
        return {
            "day_total_seconds_before": b_tot,
            "day_total_seconds_after": a_tot,
            "恋爱中_seconds_before": b_app,
            "恋爱中_seconds_after": a_app,
            "GrokBot_seconds_before": _day_app_seconds(sessions, day, "GrokBot", tz, now)[1],
            "GrokBot_seconds_after": _day_app_seconds(after, day, "GrokBot", tz, now)[1],
        }

    st = plan["per_app"].get(CANON, {})
    return {
        "generated_at": now.isoformat(),
        "canonical": CANON,
        "aliases": sorted(aliases.APP_ALIASES),
        "renamed_session_ids": sorted(rename_ids),
        "renamed_count": len(rename),
        "renamed_seconds": sum((s["end_ts"] - s["start_ts"]).total_seconds() for s in rename),
        "overlapping_alias_sessions": [
            {"id": item["session"]["id"], "overlaps": item["overlaps"]}
            for item in overlapping
        ],
        "skipped_open_alias_sessions": [s["id"] for s in skipped_open],
        "rebuild": {
            "in_scope_sessions": st.get("in_scope_sessions", 0),
            "archived": st.get("archived", 0),
            "inserted": st.get("inserted", 0),
            "kept_exact": st.get("counts", {}).get("kept_exact", 0),
            "kept_unsupported_short": st.get("counts", {}).get("kept_unsupported_short", 0),
            "archived_by_reason": {
                k: st.get("counts", {}).get(k, 0)
                for k in ("replaced", "ghost_after_close", "long_unsupported")
            },
            "pair_stats": st.get("pair_stats", {}),
        },
        "today": pack(today),
        "2026-12-02": pack(day_12_2),
        "max_day_hours_before": round(max(_daily(sessions, tz, now).values(), default=0) / 3600, 2),
        "max_day_hours_after": round(max(_daily(after, tz, now).values(), default=0) / 3600, 2),
        "days_over_24h_before": sum(1 for v in _daily(sessions, tz, now).values() if v > 86400),
        "days_over_24h_after": sum(1 for v in _daily(after, tz, now).values() if v > 86400),
        "overlaps_before": rebuild.find_overlaps(sessions),
        "overlaps_after": rebuild.find_overlaps(after),
        "events_unchanged": True,
    }


def run(mode: str) -> dict:
    mode = (mode or "").strip().lower()
    if mode not in ("dryrun", "apply", "undo"):
        return {"error": f"unknown mode {mode!r}"}
    tz = get_current_timezone()
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=rebuild.CUTOFF_MARGIN_S)
    conn = _connect()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(SCHEMA_SQL)
            if mode == "undo":
                result = _undo(cur, now)
            else:
                cur.execute("LOCK TABLE sessions IN SHARE ROW EXCLUSIVE MODE")
                if mode == "apply":
                    applied = _get(cur, APPLIED_KEY)
                    if applied:
                        conn.rollback()
                        return {"skipped": "already applied", "applied_at": applied}
                sessions, events = _load(cur)
                rename, overlapping, skipped_open = classify_alias_sessions(sessions)
                # Plan against the post-rename view so 恋爱中 sees the merged rows
                # and GrokBot open/close events (canonicalized) drive the rebuild.
                renamed_view = _apply_renames_in_memory(sessions, {s["id"] for s in rename})
                plan = rebuild.plan_rebuild(
                    renamed_view, events, tz, cutoff,
                    canonical_name=aliases.canonical_app_name,
                    scope_mode="from_first_oc",
                    only_apps={CANON},
                )
                report = build_report(sessions, rename, overlapping, skipped_open, plan, tz, now)
                report["mode"] = mode
                report["cutoff"] = cutoff.isoformat()
                if report["overlaps_after"] != 0 or report["days_over_24h_after"] != 0:
                    if mode == "apply":
                        conn.rollback()
                        return {"error": "refusing to apply: would overlap or exceed 24h", "report": report}
                if mode == "dryrun":
                    _set(cur, DRYRUN_KEY, json.dumps(report, ensure_ascii=False))
                    result = report
                else:
                    _apply(cur, rename, overlapping, plan)
                    _set(cur, REPORT_KEY, json.dumps(report, ensure_ascii=False))
                    _set(cur, APPLIED_KEY, now.isoformat())
                    result = report
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _apply(cur, rename, overlapping, plan):
    # Alias sessions that overlap 恋爱中 are archived (not renamed) so they
    # cannot double-count. None are expected in the current data.
    overlap_rows = [item["session"] for item in overlapping]
    for s in rename:
        cur.execute(
            """INSERT INTO sessions_alias_backup
                 (id, app, start_ts, end_ts, duration_seconds, end_reason,
                  created_at, source, original_app, action)
               SELECT id, app, start_ts, end_ts, duration_seconds, end_reason,
                      created_at, source, original_app, 'renamed'
                 FROM sessions WHERE id = %s
               ON CONFLICT (id) DO NOTHING""",
            (s["id"],),
        )
        cur.execute(
            """UPDATE sessions
                  SET original_app = COALESCE(original_app, app),
                      app = %s
                WHERE id = %s""",
            (CANON, s["id"]),
        )
    if overlap_rows:
        ids = [s["id"] for s in overlap_rows]
        for s in overlap_rows:
            cur.execute(
                """INSERT INTO sessions_alias_backup
                     (id, app, start_ts, end_ts, duration_seconds, end_reason,
                      created_at, source, original_app, action)
                   SELECT id, app, start_ts, end_ts, duration_seconds, end_reason,
                          created_at, source, original_app, 'archived_overlap'
                     FROM sessions WHERE id = %s
                   ON CONFLICT (id) DO NOTHING""",
                (s["id"],),
            )
        cur.execute("DELETE FROM sessions WHERE id = ANY(%s)", (ids,))

    archive = plan.get("archive") or []
    if archive:
        psycopg2.extras.execute_values(
            cur,
            """INSERT INTO sessions_toggle_backup
                 (id, app, start_ts, end_ts, duration_seconds, end_reason, created_at, archive_reason)
               SELECT s.id, s.app, s.start_ts, s.end_ts, s.duration_seconds, s.end_reason, s.created_at, v.reason
                 FROM sessions s JOIN (VALUES %s) AS v(id, reason) ON v.id = s.id
               ON CONFLICT (id) DO NOTHING""",
            [(s["id"], "alias_merge:" + reason) for s, reason in archive],
        )
        cur.execute("DELETE FROM sessions WHERE id = ANY(%s)", ([s["id"] for s, _ in archive],))
    rows = [
        (r["app"], r["start_ts"], r["end_ts"], r["duration_seconds"], END_REASON, REBUILD_SOURCE)
        for r in plan.get("insert") or []
    ]
    if rows:
        psycopg2.extras.execute_values(
            cur,
            "INSERT INTO sessions (app, start_ts, end_ts, duration_seconds, end_reason, source) VALUES %s",
            rows,
        )


def _undo(cur, now):
    cur.execute("LOCK TABLE sessions IN SHARE ROW EXCLUSIVE MODE")
    cur.execute(
        "SELECT COUNT(*) AS n FROM sessions WHERE source = %s AND end_reason = %s",
        (REBUILD_SOURCE, END_REASON),
    )
    removed = cur.fetchone()["n"]
    cur.execute("DELETE FROM sessions WHERE source = %s AND end_reason = %s", (REBUILD_SOURCE, END_REASON))
    cur.execute(
        """INSERT INTO sessions (id, app, start_ts, end_ts, duration_seconds, end_reason, created_at)
           SELECT id, app, start_ts, end_ts, duration_seconds, end_reason, created_at
             FROM sessions_toggle_backup
            WHERE restored_at IS NULL AND archive_reason LIKE 'alias_merge:%%'
           ON CONFLICT (id) DO NOTHING"""
    )
    restored_rebuild = cur.rowcount
    cur.execute(
        """UPDATE sessions_toggle_backup
              SET restored_at = NOW()
            WHERE restored_at IS NULL AND archive_reason LIKE 'alias_merge:%%'"""
    )
    # Restore renamed rows (and re-insert overlap-archived alias sessions)
    cur.execute(
        """UPDATE sessions s
              SET app = b.app,
                  original_app = b.original_app
             FROM sessions_alias_backup b
            WHERE s.id = b.id AND b.action = 'renamed' AND b.restored_at IS NULL"""
    )
    restored_renames = cur.rowcount
    cur.execute(
        """INSERT INTO sessions (id, app, start_ts, end_ts, duration_seconds, end_reason, created_at, source, original_app)
           SELECT id, app, start_ts, end_ts, duration_seconds, end_reason, created_at, source, original_app
             FROM sessions_alias_backup
            WHERE restored_at IS NULL AND action = 'archived_overlap'
           ON CONFLICT (id) DO NOTHING"""
    )
    restored_overlaps = cur.rowcount
    cur.execute("UPDATE sessions_alias_backup SET restored_at = NOW() WHERE restored_at IS NULL")
    cur.execute("DELETE FROM settings WHERE key = %s", (APPLIED_KEY,))
    result = {
        "mode": "undo",
        "removed_rebuilt": removed,
        "restored_rebuild_sessions": restored_rebuild,
        "restored_renames": restored_renames,
        "restored_overlap_archives": restored_overlaps,
        "at": now.isoformat(),
    }
    _set(cur, UNDO_KEY, json.dumps(result))
    return result
