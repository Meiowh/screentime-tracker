"""Database side of the open/close session rebuild (see src/rebuild.py for the rules).

Modes (run from main.py when env REBUILD_OPENCLOSE is set):
  dryrun - compute and store a report, change nothing
  apply  - archive toggle sessions into sessions_toggle_backup, insert rebuilt
           sessions (source='openclose_rebuild'); refuses to run twice
  undo   - remove rebuilt sessions and restore the archived ones (same ids)
Raw events are never modified or deleted.
"""

import json
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

import psycopg2.extras

from src import db, rebuild
from src.config import get_current_timezone
from src.day_totals import accumulate_daily_totals

SOURCE = "openclose_rebuild"
END_REASON = "openclose"
REPORT_KEY = "rebuild_openclose_report"
DRYRUN_KEY = "rebuild_openclose_dryrun"
APPLIED_KEY = "rebuild_openclose_applied"
UNDO_KEY = "rebuild_openclose_undo"

SCHEMA_SQL = """
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS source TEXT;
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

SAMPLE_DAYS = ["2026-04-10", "2026-06-18", "2026-07-20", "2026-12-03", "2026-12-04"]


def _daily(sessions, tz, now):
    closed_or_open = [s for s in sessions if s.get("start_ts") is not None]
    if not closed_or_open:
        return {}
    first = min(s["start_ts"] for s in closed_or_open).astimezone(tz).date()
    last = now.astimezone(tz).date()
    totals = accumulate_daily_totals(closed_or_open, first, last, tz, now)
    return {d: t.total_seconds for d, t in totals.items()}


def _hours(sessions, app, now):
    tot = 0.0
    for s in sessions:
        if s["app"] != app:
            continue
        end = s["end_ts"] or now
        tot += (end - s["start_ts"]).total_seconds()
    return tot / 3600


def build_report(sessions, plan, tz, now):
    after = rebuild.apply_plan_in_memory(sessions, plan)
    before_daily = _daily(sessions, tz, now)
    after_daily = _daily(after, tz, now)
    apps = {}
    for app, st in plan["per_app"].items():
        apps[app] = {
            "hours_before": round(_hours(sessions, app, now), 2),
            "hours_after": round(_hours(after, app, now), 2),
            "archived": st["archived"], "inserted": st["inserted"],
            "archived_hours": round(st["archived_seconds"] / 3600, 2),
            "inserted_hours": round(st["inserted_seconds"] / 3600, 2),
            "kept_exact": st["counts"].get("kept_exact", 0),
            "kept_unsupported_short": st["counts"].get("kept_unsupported_short", 0),
            "archived_by_reason": {k: st["counts"].get(k, 0)
                                   for k in ("replaced", "ghost_after_close", "long_unsupported")},
            "pairs": st["pair_stats"],
            "inserted_clipped_by_overlap": st.get("clipped_overlap", 0),
            "pairs_dropped_overlap": st.get("dropped_overlap", 0),
        }
    sample = {}
    for d in SAMPLE_DAYS:
        k = date.fromisoformat(d)
        sample[d] = {"hours_before": round(before_daily.get(k, 0) / 3600, 2),
                     "hours_after": round(after_daily.get(k, 0) / 3600, 2)}
    biggest = sorted(before_daily, key=lambda d: after_daily.get(d, 0) - before_daily[d])[:5]
    return {
        "generated_at": now.isoformat(),
        "apps": apps,
        "sessions_archived": len(plan["archive"]),
        "sessions_inserted": len(plan["insert"]),
        "sample_days": sample,
        "biggest_daily_drops": {d.isoformat(): {
            "hours_before": round(before_daily[d] / 3600, 2),
            "hours_after": round(after_daily.get(d, 0) / 3600, 2)} for d in biggest},
        "max_day_hours_before": round(max(before_daily.values(), default=0) / 3600, 2),
        "max_day_hours_after": round(max(after_daily.values(), default=0) / 3600, 2),
        "days_over_24h_before": sum(1 for v in before_daily.values() if v > 86400),
        "days_over_24h_after": sum(1 for v in after_daily.values() if v > 86400),
        "overlaps_before": rebuild.find_overlaps(sessions),
        "overlaps_after": rebuild.find_overlaps(after),
    }


def _load(cur):
    cur.execute("SELECT id, app, start_ts, end_ts, duration_seconds FROM sessions ORDER BY start_ts")
    sessions = [dict(r) for r in cur.fetchall()]
    cur.execute("SELECT type, value, ts FROM events WHERE type IN ('app_open','app_close') ORDER BY ts")
    events = [dict(r) for r in cur.fetchall()]
    return sessions, events


def _set(cur, key, value):
    cur.execute(
        """INSERT INTO settings (key, value, updated_at) VALUES (%s, %s, NOW())
           ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()""",
        (key, value),
    )


def _get(cur, key):
    cur.execute("SELECT value FROM settings WHERE key = %s", (key,))
    row = cur.fetchone()
    return row["value"] if row else None


def _connect():
    conn = db._get_conn()
    conn.autocommit = False
    return conn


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
            if mode == "undo":
                result = _undo(cur, now)
            else:
                if mode == "apply":
                    cur.execute(SCHEMA_SQL)
                    cur.execute("LOCK TABLE sessions IN SHARE ROW EXCLUSIVE MODE")
                    applied = _get(cur, APPLIED_KEY)
                    if applied:
                        conn.rollback()
                        return {"skipped": "already applied", "applied_at": applied}
                sessions, events = _load(cur)
                plan = rebuild.plan_rebuild(sessions, events, tz, cutoff)
                report = build_report(sessions, plan, tz, now)
                report["mode"] = mode
                report["cutoff"] = cutoff.isoformat()
                if mode == "dryrun":
                    _set(cur, DRYRUN_KEY, json.dumps(report, ensure_ascii=False))
                    result = report
                else:
                    if report["overlaps_after"] != 0 or report["days_over_24h_after"] != 0:
                        conn.rollback()
                        return {"error": "refusing to apply: rebuilt data would overlap", "report": report}
                    _apply(cur, plan)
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


def _apply(cur, plan):
    ids = [s["id"] for s, _ in plan["archive"]]
    if ids:
        psycopg2.extras.execute_values(
            cur,
            """INSERT INTO sessions_toggle_backup
                 (id, app, start_ts, end_ts, duration_seconds, end_reason, created_at, archive_reason)
               SELECT s.id, s.app, s.start_ts, s.end_ts, s.duration_seconds, s.end_reason, s.created_at, v.reason
                 FROM sessions s JOIN (VALUES %s) AS v(id, reason) ON v.id = s.id
               ON CONFLICT (id) DO NOTHING""",
            [(s["id"], reason) for s, reason in plan["archive"]],
        )
        cur.execute("DELETE FROM sessions WHERE id = ANY(%s)", (ids,))
    rows = [(r["app"], r["start_ts"], r["end_ts"], r["duration_seconds"], END_REASON, SOURCE)
            for r in plan["insert"]]
    if rows:
        psycopg2.extras.execute_values(
            cur,
            "INSERT INTO sessions (app, start_ts, end_ts, duration_seconds, end_reason, source) VALUES %s",
            rows,
        )


def _undo(cur, now):
    cur.execute("LOCK TABLE sessions IN SHARE ROW EXCLUSIVE MODE")
    cur.execute("SELECT COUNT(*) AS n FROM sessions WHERE source = %s AND end_reason = %s", (SOURCE, END_REASON))
    removed = cur.fetchone()["n"]
    cur.execute("SELECT COUNT(*) AS n FROM sessions WHERE source = %s AND end_reason <> %s", (SOURCE, END_REASON))
    kept_edited = cur.fetchone()["n"]
    cur.execute("DELETE FROM sessions WHERE source = %s AND end_reason = %s", (SOURCE, END_REASON))
    cur.execute(
        """INSERT INTO sessions (id, app, start_ts, end_ts, duration_seconds, end_reason, created_at)
           SELECT id, app, start_ts, end_ts, duration_seconds, end_reason, created_at
             FROM sessions_toggle_backup WHERE restored_at IS NULL
           ON CONFLICT (id) DO NOTHING""")
    restored = cur.rowcount
    cur.execute("UPDATE sessions_toggle_backup SET restored_at = NOW() WHERE restored_at IS NULL")
    cur.execute("DELETE FROM settings WHERE key = %s", (APPLIED_KEY,))
    result = {"mode": "undo", "removed_rebuilt": removed, "restored_toggle_sessions": restored,
              "rebuilt_rows_kept_because_edited": kept_edited, "at": now.isoformat()}
    _set(cur, UNDO_KEY, json.dumps(result))
    return result
