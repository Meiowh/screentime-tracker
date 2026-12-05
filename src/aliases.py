"""Map incoming shortcut app names to a canonical session name.

小拾 confirmed GrokBot (and 'Grok Bot') is the same app as 恋爱中.
Raw event payloads keep the original name in events.value so they stay
recoverable. Sessions, totals, toggle logic, and the open/close rebuild
all use the canonical name.
"""

# Incoming name (after whitespace trim) -> canonical session name.
# Historical toggle name "Grok" is intentionally not mapped; that was a
# different display name used for months and has not been confirmed.
APP_ALIASES = {
    "GrokBot": "恋爱中",
    "Grok Bot": "恋爱中",
}

_LOOKUP = {key.casefold(): value for key, value in APP_ALIASES.items()}


def normalize_app_name(name: str | None) -> str:
    """Strip and collapse whitespace; empty stays empty."""
    if not name:
        return ""
    return " ".join(str(name).split())


def canonical_app_name(name: str | None) -> str:
    """Return the session-facing name for an incoming (or stored) app name."""
    cleaned = normalize_app_name(name)
    if not cleaned:
        return cleaned
    return _LOOKUP.get(cleaned.casefold(), cleaned)


def aliased_original(name: str | None) -> str | None:
    """If `name` is an alias, return the cleaned original; otherwise None."""
    cleaned = normalize_app_name(name)
    if cleaned and canonical_app_name(cleaned) != cleaned:
        return cleaned
    return None


def classify_alias_sessions(sessions, canon="恋爱中"):
    """Split alias-named sessions into those that can be renamed vs overlaps.

    A session whose app name maps to `canon` but is not already `canon` is an
    alias row. If it overlaps a session already named `canon`, it must not be
    renamed (that would double-count). Open alias sessions are reported
    separately and left alone.
    """
    love = [s for s in sessions if s["app"] == canon]
    rename, overlapping, skipped_open = [], [], []
    for s in sessions:
        if canonical_app_name(s["app"]) != canon or s["app"] == canon:
            continue
        if s["end_ts"] is None:
            skipped_open.append(s)
            continue
        hits = []
        for other in love:
            other_end = other["end_ts"]
            if other_end is None:
                if other["start_ts"] < s["end_ts"]:
                    hits.append(other)
            elif s["start_ts"] < other_end and s["end_ts"] > other["start_ts"]:
                hits.append(other)
        if hits:
            overlapping.append({"session": s, "overlaps": [o["id"] for o in hits]})
        else:
            rename.append(s)
    return rename, overlapping, skipped_open
