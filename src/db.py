"""PostgreSQL database layer — connection, schema, queries."""

import time
import psycopg2
import psycopg2.extras
from contextlib import contextmanager
from src.config import DATABASE_URL

# ---------------------------------------------------------------------------
# Connection helpers
# ---------------------------------------------------------------------------

def _get_conn():
    """Create a new database connection.  Retries once on cold-start failure."""
    for attempt in range(3):
        try:
            conn = psycopg2.connect(DATABASE_URL, connect_timeout=10)
            conn.autocommit = True
            return conn
        except psycopg2.OperationalError:
            if attempt < 2:
                time.sleep(1)
            else:
                raise


@contextmanager
def get_cursor():
    """Yield a dict-cursor, closing the connection afterwards."""
    conn = _get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            yield cur
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
    id SERIAL PRIMARY KEY,
    type TEXT NOT NULL,
    value TEXT,
    ts TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    auto BOOLEAN DEFAULT FALSE,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_events_type_ts ON events(type, ts);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);

CREATE TABLE IF NOT EXISTS sessions (
    id SERIAL PRIMARY KEY,
    app TEXT NOT NULL,
    start_ts TIMESTAMPTZ NOT NULL,
    end_ts TIMESTAMPTZ,
    duration_seconds INTEGER,
    end_reason TEXT DEFAULT 'unknown',
    created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_sessions_app_start ON sessions(app, start_ts);
CREATE INDEX IF NOT EXISTS idx_sessions_start ON sessions(start_ts);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

INSERT INTO settings (key, value) VALUES ('timezone_offset', '-4')
ON CONFLICT (key) DO NOTHING;
INSERT INTO settings (key, value) VALUES ('timezone_name', 'America/New_York')
ON CONFLICT (key) DO NOTHING;

ALTER TABLE sessions ADD COLUMN IF NOT EXISTS source TEXT;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS original_app TEXT;
"""


def init_db():
    """Create tables and indexes if they do not exist."""
    with get_cursor() as cur:
        cur.execute(_SCHEMA_SQL)
    print("[db] Schema initialized.")


# ---------------------------------------------------------------------------
# Event helpers
# ---------------------------------------------------------------------------

def insert_event(event_type: str, value: str | None = None, auto: bool = False):
    """Insert a row into the events table and return its id."""
    with get_cursor() as cur:
        cur.execute(
            "INSERT INTO events (type, value, auto) VALUES (%s, %s, %s) RETURNING id, ts",
            (event_type, value, auto),
        )
        return dict(cur.fetchone())


def get_events_since(since_sql: str, event_type: str | None = None):
    """Return events since a TIMESTAMPTZ expression (e.g. NOW() - INTERVAL '24 hours')."""
    if event_type:
        sql = f"SELECT * FROM events WHERE ts >= ({since_sql}) AND type = %s ORDER BY ts"
        params = (event_type,)
    else:
        sql = f"SELECT * FROM events WHERE ts >= ({since_sql}) ORDER BY ts"
        params = ()
    with get_cursor() as cur:
        cur.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]


def get_events_between(start_sql: str, end_sql: str, event_type: str | None = None):
    """Return events between two TIMESTAMPTZ expressions."""
    if event_type:
        sql = f"SELECT * FROM events WHERE ts >= ({start_sql}) AND ts < ({end_sql}) AND type = %s ORDER BY ts"
        params = (event_type,)
    else:
        sql = f"SELECT * FROM events WHERE ts >= ({start_sql}) AND ts < ({end_sql}) ORDER BY ts"
        params = ()
    with get_cursor() as cur:
        cur.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]


# ---------------------------------------------------------------------------
# Session helpers
# ---------------------------------------------------------------------------

def get_active_session():
    """Return the currently open session (end_ts IS NULL), or None."""
    with get_cursor() as cur:
        cur.execute(
            "SELECT * FROM sessions WHERE end_ts IS NULL ORDER BY start_ts DESC LIMIT 1"
        )
        row = cur.fetchone()
        return dict(row) if row else None


def get_last_closed_session_for_app(app_name: str):
    """Return the most recently closed session for a specific app, or None."""
    with get_cursor() as cur:
        cur.execute(
            "SELECT * FROM sessions WHERE app = %s AND end_ts IS NOT NULL ORDER BY end_ts DESC LIMIT 1",
            (app_name,),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def get_all_active_sessions():
    """Return ALL currently open sessions (end_ts IS NULL)."""
    with get_cursor() as cur:
        cur.execute(
            "SELECT * FROM sessions WHERE end_ts IS NULL ORDER BY start_ts DESC"
        )
        return [dict(r) for r in cur.fetchall()]


def create_session(app: str, original_app: str | None = None):
    """Open a new session for the given app.

    `original_app` records the incoming shortcut name when it is an alias of
    `app` (for example GrokBot -> 恋爱中). Raw events still store that name.
    """
    with get_cursor() as cur:
        cur.execute(
            """INSERT INTO sessions (app, start_ts, original_app)
               VALUES (%s, NOW(), %s) RETURNING *""",
            (app, original_app),
        )
        return dict(cur.fetchone())


def close_session(session_id: int, end_reason: str = "manual", end_ts_expr: str = "NOW()"):
    """Close a session: set end_ts, compute duration, record reason."""
    with get_cursor() as cur:
        cur.execute(
            f"""UPDATE sessions
               SET end_ts = {end_ts_expr},
                   duration_seconds = EXTRACT(EPOCH FROM ({end_ts_expr} - start_ts))::int,
                   end_reason = %s
             WHERE id = %s
         RETURNING *""",
            (end_reason, session_id),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def update_session_end(session_id: int, new_end_ts: str):
    """Manual correction: update a session's end_ts and recalculate duration."""
    return update_session(session_id, new_end_ts=new_end_ts)


def update_session(
    session_id: int,
    new_end_ts: str | None = None,
    new_start_ts: str | None = None,
    app: str | None = None,
):
    """Manual correction: update start and/or end (and optional app name).

    Recalculates duration_seconds when an end time is present after the update.
    Previously, the dashboard sent start_ts but only end_ts was written back.
    """
    with get_cursor() as cur:
        cur.execute("SELECT * FROM sessions WHERE id = %s", (session_id,))
        row = cur.fetchone()
        if not row:
            return None

        start = new_start_ts if new_start_ts else row["start_ts"]
        end = new_end_ts if new_end_ts else row["end_ts"]
        app_name = app.strip() if isinstance(app, str) and app.strip() else row["app"]

        if end is not None:
            cur.execute(
                """UPDATE sessions
                   SET start_ts = %s::timestamptz,
                       end_ts = %s::timestamptz,
                       app = %s,
                       duration_seconds = EXTRACT(EPOCH FROM (%s::timestamptz - %s::timestamptz))::int,
                       end_reason = 'corrected'
                 WHERE id = %s
             RETURNING *""",
                (start, end, app_name, end, start, session_id),
            )
        else:
            cur.execute(
                """UPDATE sessions
                   SET start_ts = %s::timestamptz,
                       app = %s,
                       end_reason = 'corrected'
                 WHERE id = %s
             RETURNING *""",
                (start, app_name, session_id),
            )
        updated = cur.fetchone()
        return dict(updated) if updated else None


def delete_session(session_id: int):
    """Delete a session by id."""
    with get_cursor() as cur:
        cur.execute("DELETE FROM sessions WHERE id = %s RETURNING id", (session_id,))
        row = cur.fetchone()
        return dict(row) if row else None


def get_sessions_today(tz_name: str):
    """All sessions that overlap with today in the given timezone.
    Includes sessions that started yesterday but ended today (cross-midnight)."""
    with get_cursor() as cur:
        cur.execute(
            """SELECT * FROM sessions
             WHERE (
               -- Started today
               start_ts >= date_trunc('day', NOW() AT TIME ZONE %s) AT TIME ZONE %s
               -- OR started before today but ended today or still active (cross-midnight)
               OR (start_ts < date_trunc('day', NOW() AT TIME ZONE %s) AT TIME ZONE %s
                   AND (end_ts IS NULL OR end_ts >= date_trunc('day', NOW() AT TIME ZONE %s) AT TIME ZONE %s))
             )
             ORDER BY start_ts""",
            (tz_name, tz_name, tz_name, tz_name, tz_name, tz_name),
        )
        return [dict(r) for r in cur.fetchall()]


def get_sessions_for_date(date_str: str, tz_name: str):
    """All sessions that overlap with a specific date (YYYY-MM-DD) in the given timezone.
    Includes cross-midnight sessions from the previous day."""
    with get_cursor() as cur:
        cur.execute(
            """SELECT * FROM sessions
             WHERE (
               -- Started on this date
               (start_ts >= (%s::date AT TIME ZONE %s)
                AND start_ts < ((%s::date + INTERVAL '1 day') AT TIME ZONE %s))
               -- OR started before this date but ended on this date or later
               OR (start_ts < (%s::date AT TIME ZONE %s)
                   AND (end_ts IS NULL OR end_ts >= (%s::date AT TIME ZONE %s)))
             )
             ORDER BY start_ts""",
            (date_str, tz_name, date_str, tz_name, date_str, tz_name, date_str, tz_name),
        )
        return [dict(r) for r in cur.fetchall()]


def get_sessions_between_dates(start_date: str, end_date: str, tz_name: str):
    """Sessions between two dates (inclusive start, exclusive end)."""
    with get_cursor() as cur:
        cur.execute(
            """SELECT * FROM sessions
             WHERE start_ts >= (%s::date AT TIME ZONE %s)
               AND start_ts < ((%s::date + INTERVAL '1 day') AT TIME ZONE %s)
             ORDER BY start_ts""",
            (start_date, tz_name, end_date, tz_name),
        )
        return [dict(r) for r in cur.fetchall()]


def get_sessions_for_month(year: int, month: int, tz_name: str):
    """All sessions for a given year/month in the given timezone."""
    with get_cursor() as cur:
        cur.execute(
            """SELECT * FROM sessions
             WHERE start_ts >= (make_date(%s, %s, 1) AT TIME ZONE %s)
               AND start_ts < ((make_date(%s, %s, 1) + INTERVAL '1 month') AT TIME ZONE %s)
             ORDER BY start_ts""",
            (year, month, tz_name, year, month, tz_name),
        )
        return [dict(r) for r in cur.fetchall()]


def get_sessions_today_et(tz_name: str):
    """All sessions that overlap with today in the given timezone (includes cross-midnight)."""
    with get_cursor() as cur:
        cur.execute(
            """SELECT * FROM sessions
             WHERE (
               -- Started today
               (start_ts >= date_trunc('day', NOW() AT TIME ZONE %s) AT TIME ZONE %s
                AND start_ts < (date_trunc('day', NOW() AT TIME ZONE %s) + INTERVAL '1 day') AT TIME ZONE %s)
               -- OR cross-midnight: started yesterday but ended today or still active
               OR (start_ts < date_trunc('day', NOW() AT TIME ZONE %s) AT TIME ZONE %s
                   AND (end_ts IS NULL OR end_ts >= date_trunc('day', NOW() AT TIME ZONE %s) AT TIME ZONE %s))
             )
             ORDER BY start_ts DESC""",
            (tz_name, tz_name, tz_name, tz_name, tz_name, tz_name, tz_name, tz_name),
        )
        return [dict(r) for r in cur.fetchall()]


def get_recent_sessions(limit: int = 30):
    """Most recent sessions."""
    with get_cursor() as cur:
        cur.execute(
            "SELECT * FROM sessions ORDER BY start_ts DESC LIMIT %s", (limit,)
        )
        return [dict(r) for r in cur.fetchall()]


def get_stale_sessions(hours: int):
    """Open sessions older than N hours."""
    with get_cursor() as cur:
        cur.execute(
            """SELECT * FROM sessions
             WHERE end_ts IS NULL
               AND start_ts < NOW() - make_interval(hours => %s)""",
            (hours,),
        )
        return [dict(r) for r in cur.fetchall()]


def get_sessions_in_hour_range(start_hour: int, end_hour: int, tz_name: str, days_back: int = 0):
    """Sessions active during a specific hour range (for night owl detection)."""
    with get_cursor() as cur:
        cur.execute(
            """SELECT * FROM sessions
             WHERE start_ts >= NOW() - make_interval(days => %s)
               AND (
                   EXTRACT(HOUR FROM start_ts AT TIME ZONE %s) >= %s
                   AND EXTRACT(HOUR FROM start_ts AT TIME ZONE %s) < %s
               )
             ORDER BY start_ts DESC""",
            (days_back if days_back > 0 else 1, tz_name, start_hour, tz_name, end_hour),
        )
        return [dict(r) for r in cur.fetchall()]


def get_last_event_time():
    """Timestamp of the most recent event (excluding observation-only app_open/app_close)."""
    with get_cursor() as cur:
        cur.execute("SELECT MAX(ts) as last_ts FROM events WHERE type NOT IN ('app_open', 'app_close')")
        row = cur.fetchone()
        return row["last_ts"] if row else None


def get_sessions_for_app_today(app: str, tz_name: str):
    """All sessions for a specific app today."""
    with get_cursor() as cur:
        cur.execute(
            """SELECT * FROM sessions
             WHERE app = %s
               AND start_ts >= date_trunc('day', NOW() AT TIME ZONE %s) AT TIME ZONE %s
             ORDER BY start_ts""",
            (app, tz_name, tz_name),
        )
        return [dict(r) for r in cur.fetchall()]


def get_sessions_overlapping_range(range_start, range_end):
    """Sessions that overlap [range_start, range_end).

    range_start and range_end should be timezone-aware datetimes.
    An open session (end_ts IS NULL) is treated as still running.
    """
    with get_cursor() as cur:
        cur.execute(
            """SELECT * FROM sessions
             WHERE start_ts < %s
               AND (end_ts IS NULL OR end_ts > %s)
             ORDER BY start_ts""",
            (range_end, range_start),
        )
        return [dict(r) for r in cur.fetchall()]


def get_weekly_sessions(tz_name: str):
    """All sessions from the last 7 days."""
    with get_cursor() as cur:
        cur.execute(
            """SELECT * FROM sessions
             WHERE start_ts >= (date_trunc('day', NOW() AT TIME ZONE %s) - INTERVAL '6 days') AT TIME ZONE %s
             ORDER BY start_ts""",
            (tz_name, tz_name),
        )
        return [dict(r) for r in cur.fetchall()]


def get_hourly_distribution(tz_name: str, days_back: int = 7):
    """Aggregate screen time by hour-of-day over the last N days."""
    with get_cursor() as cur:
        cur.execute(
            """SELECT
                 EXTRACT(HOUR FROM start_ts AT TIME ZONE %s)::int AS hour,
                 COUNT(*) AS session_count,
                 COALESCE(SUM(duration_seconds), 0)::int AS total_seconds
               FROM sessions
               WHERE start_ts >= NOW() - make_interval(days => %s)
                 AND duration_seconds IS NOT NULL
               GROUP BY hour
               ORDER BY hour""",
            (tz_name, days_back),
        )
        return [dict(r) for r in cur.fetchall()]


def get_events_recent(limit: int = 30):
    """Most recent events, newest first."""
    with get_cursor() as cur:
        cur.execute(
            "SELECT * FROM events ORDER BY ts DESC LIMIT %s", (limit,)
        )
        return [dict(r) for r in cur.fetchall()]


def get_events_by_type_today(event_type: str, tz_name: str):
    """All events of a given type today."""
    with get_cursor() as cur:
        cur.execute(
            """SELECT * FROM events
             WHERE type = %s
               AND ts >= date_trunc('day', NOW() AT TIME ZONE %s) AT TIME ZONE %s
             ORDER BY ts""",
            (event_type, tz_name, tz_name),
        )
        return [dict(r) for r in cur.fetchall()]


def get_events_by_types_recent(types: list[str], days: int = 3):
    """Return events matching any of the given types from the last N days, newest first."""
    with get_cursor() as cur:
        cur.execute(
            """SELECT * FROM events
             WHERE type = ANY(%s)
               AND ts >= NOW() - make_interval(days => %s)
             ORDER BY ts DESC""",
            (types, days),
        )
        return [dict(r) for r in cur.fetchall()]


def get_latest_event_by_type(event_type: str):
    """Return the single most recent event of the given type, or None."""
    with get_cursor() as cur:
        cur.execute(
            "SELECT * FROM events WHERE type = %s ORDER BY ts DESC LIMIT 1",
            (event_type,),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def get_latest_events_by_types(types: list[str]) -> dict:
    """Return the most recent event for each type in one query. Returns {type: row_dict}."""
    with get_cursor() as cur:
        cur.execute(
            """SELECT DISTINCT ON (type) * FROM events
             WHERE type = ANY(%s)
             ORDER BY type, ts DESC""",
            (types,),
        )
        return {row["type"]: dict(row) for row in cur.fetchall()}


def get_month_day_totals(year: int, month: int, tz_name: str) -> list[dict]:
    """Get per-day total seconds for a month using SQL aggregation."""
    with get_cursor() as cur:
        cur.execute(
            """SELECT
                 EXTRACT(DAY FROM start_ts AT TIME ZONE %s)::int AS day,
                 COALESCE(SUM(duration_seconds), 0)::int AS total_seconds,
                 COUNT(*) AS session_count
               FROM sessions
               WHERE start_ts AT TIME ZONE %s >= make_date(%s, %s, 1)::date
                 AND start_ts AT TIME ZONE %s < (make_date(%s, %s, 1)::date + interval '1 month')
                 AND duration_seconds IS NOT NULL
               GROUP BY 1
               ORDER BY 1""",
            (tz_name, tz_name, year, month, tz_name, year, month),
        )
        return [dict(r) for r in cur.fetchall()]


def delete_event(event_id: int):
    """Delete an event by id."""
    with get_cursor() as cur:
        cur.execute("DELETE FROM events WHERE id = %s RETURNING id", (event_id,))
        row = cur.fetchone()
        return dict(row) if row else None


# ---------------------------------------------------------------------------
# Settings helpers
# ---------------------------------------------------------------------------

def get_setting(key: str, default: str = '') -> str:
    """Get a setting value by key."""
    with get_cursor() as cur:
        cur.execute("SELECT value FROM settings WHERE key = %s", (key,))
        row = cur.fetchone()
        return row["value"] if row else default


def set_setting(key: str, value: str):
    """Set a setting value (upsert)."""
    with get_cursor() as cur:
        cur.execute(
            """INSERT INTO settings (key, value, updated_at)
               VALUES (%s, %s, NOW())
               ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
            RETURNING key, value""",
            (key, value),
        )
        return dict(cur.fetchone())


def export_rows(table: str, after_id: int, limit: int):
    """Read-only: rows of sessions/events with id > after_id, ordered by id (JSON-safe)."""
    if table not in ("sessions", "events"):
        raise ValueError("unsupported table")
    with get_cursor() as cur:
        cur.execute(f"SELECT * FROM {table} WHERE id > %s ORDER BY id LIMIT %s", (after_id, limit))
        rows = []
        for r in cur.fetchall():
            rows.append({k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in dict(r).items()})
        return rows
