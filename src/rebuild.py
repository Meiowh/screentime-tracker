"""Rebuild old sessions from explicit app_open / app_close events.

Pure logic only (no database access) so it can be unit-tested.

Background
----------
The iPhone sends two parallel signals:
  * app_toggle  - one flip per app event. The server turns flips into sessions,
                  so a late or lost flip can invert everything after it.
  * app_open / app_close - explicit, so a lost signal only loses that one event.

For apps that have open/close events we trust the explicit pairs and replace the
toggle sessions on the days where those events exist.  Toggle-only apps, and
days without any open/close event for the app, are never touched.

Rules, per app A (all times compared in absolute time):
  1. Pairs: app_open followed by the next app_close, with no other app_open in
     between.  Orphan closes, opens that are followed by another open, and pairs
     longer than MAX_PAIR_S are not used (they are counted in the report).
  2. Scope: closed toggle sessions of A that started on a local day (tz) on which
     A has at least one open/close event, and that ended before the cutoff.
  3. For every session in scope:
       - exact match with a pair (start and end within EXACT_TOL_S) -> keep as is
       - overlaps a pair but not exact                              -> archive
         (the pair replaces it)
       - overlaps no pair and starts <= GHOST_WINDOW_S after an explicit close
         ("late close read as a reopen" ghost)                       -> archive
       - overlaps no pair and lasted > LONG_UNSUPPORTED_S           -> archive
       - anything else (short, no open/close evidence either way)   -> keep
  4. Every pair that is not already an exact kept session is inserted.
  5. Inserted sessions never overlap any other kept/inserted session (the tracker
     is "one app at a time"): they are trimmed, or dropped if nothing is left.
Nothing is deleted from the events table; archived sessions go to a backup table.
"""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import datetime, timedelta

GHOST_WINDOW_S = 60
LONG_UNSUPPORTED_S = 30 * 60
MAX_PAIR_S = 12 * 3600
EXACT_TOL_S = 3
MIN_PAIR_S = 1
CUTOFF_MARGIN_S = 5 * 60


def _secs(a, b):
    return (b - a).total_seconds()


def build_pairs(events, cutoff):
    """events: list of (ts, 'app_open'|'app_close') for ONE app.

    Returns (pairs, stats); pairs are (start, end) tuples sorted by start.
    """
    pairs = []
    stats = {"pairs": 0, "orphan_close": 0, "open_without_close": 0,
             "too_long": 0, "too_short": 0, "unclosed_at_end": 0}
    open_ts = None
    for ts, typ in sorted(events, key=lambda e: e[0]):
        if ts >= cutoff:
            continue
        if typ == "app_open":
            if open_ts is not None:
                stats["open_without_close"] += 1
            open_ts = ts
        elif typ == "app_close":
            if open_ts is None:
                stats["orphan_close"] += 1
                continue
            dur = _secs(open_ts, ts)
            if dur > MAX_PAIR_S:
                stats["too_long"] += 1
            elif dur < MIN_PAIR_S:
                stats["too_short"] += 1
            else:
                pairs.append((open_ts, ts))
                stats["pairs"] += 1
            open_ts = None
    if open_ts is not None:
        stats["unclosed_at_end"] += 1
    return pairs, stats


class _Index:
    """Overlap lookup over intervals sorted by start (does not assume exclusivity)."""

    def __init__(self, intervals):
        self.items = sorted(intervals, key=lambda x: (x[0], x[1]))
        self.starts = [x[0] for x in self.items]
        self.max_end = []
        m = None
        for x in self.items:
            m = x[1] if m is None or x[1] > m else m
            self.max_end.append(m)

    def overlapping(self, start, end):
        """Items with item.start < end and item.end > start."""
        hi = bisect_left(self.starts, end)
        lo = bisect_right(self.max_end, start)  # first idx whose prefix max end > start
        return [x for x in self.items[lo:hi] if x[1] > start]


def plan_rebuild(sessions, events, tz, cutoff, canonical_name=None,
                 scope_mode="oc_days", only_apps=None):
    """Decide what to archive and what to insert.

    sessions: dicts with id, app, start_ts, end_ts (tz-aware or None), duration_seconds
    events:   dicts with type, value, ts (tz-aware)
    canonical_name: optional callable(name) -> name (e.g. aliases.canonical_app_name).
        Applied to event values and session app names when grouping.
    scope_mode:
        "oc_days"       – every closed session that started on a local day with
                          at least one open/close event (original behaviour).
        "from_first_oc" – only sessions that start at or after that day's first
                          open/close event, or that overlap a pair / sit in the
                          late-close ghost window. Use this when open/close
                          recording started mid-day, so earlier toggle sessions
                          are left alone.
    only_apps: optional iterable of canonical app names to process.
    Returns a dict: archive [(session, reason)], insert [dict], per_app stats.
    """
    canon = canonical_name or (lambda n: n)
    wanted = set(only_apps) if only_apps is not None else None

    oc_events = defaultdict(list)
    for e in events:
        if e["type"] in ("app_open", "app_close") and e["ts"] < cutoff:
            app = canon(e["value"])
            if not app:
                continue
            if wanted is not None and app not in wanted:
                continue
            oc_events[app].append((e["ts"], e["type"]))

    by_app = defaultdict(list)
    for s in sessions:
        app = canon(s["app"])
        if wanted is not None and app not in wanted:
            continue
        row = dict(s)
        row["app"] = app
        by_app[app].append(row)

    archive = {}          # session id -> (session, reason)
    candidates = []       # inserted sessions before overlap resolution
    per_app = {}

    for app in sorted(oc_events):
        evs = sorted(oc_events[app], key=lambda e: e[0])
        pairs, pstats = build_pairs(evs, cutoff)
        covered_days = {ts.astimezone(tz).date() for ts, _ in evs}
        pair_idx = _Index([(a, b) for a, b in pairs])
        ev_ts = [t for t, _ in evs]
        first_oc_on_day = {}
        for ts, _ in evs:
            d = ts.astimezone(tz).date()
            first_oc_on_day[d] = ts if d not in first_oc_on_day else min(first_oc_on_day[d], ts)

        scope = []
        for s in by_app.get(app, []):
            if s["end_ts"] is None or s["end_ts"] > cutoff:
                continue
            day = s["start_ts"].astimezone(tz).date()
            if day not in covered_days:
                continue
            if scope_mode == "from_first_oc":
                first = first_oc_on_day[day]
                overlaps = bool(pair_idx.overlapping(s["start_ts"], s["end_ts"]))
                i = bisect_right(ev_ts, s["start_ts"]) - 1
                late_close = (i >= 0 and evs[i][1] == "app_close"
                              and _secs(evs[i][0], s["start_ts"]) <= GHOST_WINDOW_S)
                if s["start_ts"] < first and not overlaps and not late_close:
                    continue
            scope.append(s)

        matched_pairs = set()
        counts = defaultdict(int)
        secs = defaultdict(float)
        for s in scope:
            dur = _secs(s["start_ts"], s["end_ts"])
            ov = pair_idx.overlapping(s["start_ts"], s["end_ts"])
            if ov:
                exact = [p for p in ov
                         if abs(_secs(p[0], s["start_ts"])) <= EXACT_TOL_S
                         and abs(_secs(p[1], s["end_ts"])) <= EXACT_TOL_S]
                if exact:
                    matched_pairs.add(exact[0])
                    counts["kept_exact"] += 1
                    secs["kept_exact"] += dur
                else:
                    archive[s["id"]] = (s, "replaced_by_openclose")
                    counts["replaced"] += 1
                    secs["replaced"] += dur
                continue
            i = bisect_right(ev_ts, s["start_ts"]) - 1
            late_close = (i >= 0 and evs[i][1] == "app_close"
                          and _secs(evs[i][0], s["start_ts"]) <= GHOST_WINDOW_S)
            if late_close:
                archive[s["id"]] = (s, "ghost_after_close")
                counts["ghost_after_close"] += 1
                secs["ghost_after_close"] += dur
            elif dur > LONG_UNSUPPORTED_S:
                archive[s["id"]] = (s, "long_unsupported")
                counts["long_unsupported"] += 1
                secs["long_unsupported"] += dur
            else:
                counts["kept_unsupported_short"] += 1
                secs["kept_unsupported_short"] += dur

        n_new = 0
        for p in pairs:
            if p in matched_pairs:
                continue
            candidates.append({"app": app, "start_ts": p[0], "end_ts": p[1]})
            n_new += 1

        per_app[app] = {
            "oc_days": len(covered_days), "pair_stats": pstats,
            "in_scope_sessions": len(scope),
            "in_scope_seconds_before": sum(_secs(s["start_ts"], s["end_ts"]) for s in scope),
            "counts": dict(counts), "seconds": dict(secs),
            "pairs_to_insert": n_new,
        }

    # --- overlap resolution: inserted sessions yield to every other session ---
    fixed = [(s["start_ts"], s["end_ts"]) for s in sessions
             if s["id"] not in archive and s["end_ts"] is not None]
    open_sessions = [s for s in sessions if s["end_ts"] is None]
    fixed_idx = _Index(fixed)
    placed = []
    inserted = []
    dropped = []
    clipped = []
    for c in sorted(candidates, key=lambda c: (c["start_ts"], c["end_ts"])):
        start, end = c["start_ts"], c["end_ts"]
        orig = (start, end)
        placed_idx = _Index(placed) if placed else None
        for _ in range(50):
            hits = fixed_idx.overlapping(start, end)
            if placed_idx:
                hits += placed_idx.overlapping(start, end)
            hits += [(s["start_ts"], datetime.max.replace(tzinfo=start.tzinfo))
                     for s in open_sessions if s["start_ts"] < end]
            if not hits:
                break
            h = min(hits)  # earliest-starting conflicting item
            if h[0] <= start:
                start = max(start, h[1])
            elif h[1] >= end:
                end = min(end, h[0])
            else:  # conflicting item strictly inside: keep the longer side
                left, right = _secs(start, h[0]), _secs(h[1], end)
                if left >= right:
                    end = h[0]
                else:
                    start = h[1]
            if end <= start:
                break
        if _secs(start, end) < MIN_PAIR_S or end <= start:
            dropped.append({"app": c["app"], "start_ts": orig[0], "end_ts": orig[1]})
            per_app[c["app"]].setdefault("dropped_overlap", 0)
            per_app[c["app"]]["dropped_overlap"] += 1
            continue
        if (start, end) != orig:
            clipped.append(c["app"])
            per_app[c["app"]].setdefault("clipped_overlap", 0)
            per_app[c["app"]]["clipped_overlap"] += 1
        row = {"app": c["app"], "start_ts": start, "end_ts": end,
               "duration_seconds": int(_secs(start, end))}
        inserted.append(row)
        placed.append((start, end))

    for app, st in per_app.items():
        mine = [r for r in inserted if r["app"] == app]
        st["inserted"] = len(mine)
        st["inserted_seconds"] = sum(r["duration_seconds"] for r in mine)
        st["archived"] = sum(1 for s, _ in archive.values() if s["app"] == app)
        st["archived_seconds"] = sum(_secs(s["start_ts"], s["end_ts"])
                                     for s, _ in archive.values() if s["app"] == app)

    return {
        "archive": sorted(archive.values(), key=lambda x: x[0]["start_ts"]),
        "insert": inserted,
        "dropped": dropped,
        "per_app": per_app,
    }


def find_overlaps(sessions):
    """Count overlapping pairs among closed sessions (should be 0)."""
    items = sorted((s["start_ts"], s["end_ts"]) for s in sessions if s["end_ts"] is not None)
    n, max_end = 0, None
    for a, b in items:
        if max_end is not None and a < max_end:
            n += 1
        max_end = b if max_end is None or b > max_end else max_end
    return n


def apply_plan_in_memory(sessions, plan):
    """Return the session list as it would be after the plan (for reports/tests)."""
    drop = {s["id"] for s, _ in plan["archive"]}
    out = [s for s in sessions if s["id"] not in drop]
    for r in plan["insert"]:
        out.append({"id": None, "app": r["app"], "start_ts": r["start_ts"],
                    "end_ts": r["end_ts"], "duration_seconds": r["duration_seconds"]})
    return out
