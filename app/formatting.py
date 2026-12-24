"""Shared display formatting helpers and UI defaults."""
from datetime import datetime, timezone

DEFAULT_BACKUP_MODE = "automatic"


def _parse_utc_datetime(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        raw = str(value).strip()
        if not raw:
            return None
        normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        try:
            dt = datetime.fromisoformat(normalized)
        except ValueError:
            return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc)
    return dt.replace(tzinfo=timezone.utc)


def format_utc(value, now=None):
    """Format a datetime or ISO-8601 timestamp in UTC, including year when not current."""
    if value is None:
        return ""
    raw_str = value if isinstance(value, datetime) else str(value).strip()
    if not raw_str:
        return ""
    dt = _parse_utc_datetime(value)
    if dt is None:
        return str(raw_str)
    ref = _parse_utc_datetime(now) if now is not None else datetime.now(timezone.utc)
    if dt.year != ref.year:
        return dt.strftime("%d %b %Y %H:%M UTC")
    return dt.strftime("%d %b %H:%M UTC")


def format_duration(started_at, finished_at):
    """Format elapsed duration between two UTC timestamps for task history."""
    start = _parse_utc_datetime(started_at)
    end = _parse_utc_datetime(finished_at)
    if start is None or end is None:
        return ""
    total_seconds = int((end - start).total_seconds())
    if total_seconds < 0:
        return ""
    if total_seconds < 60:
        return f"{total_seconds}s"
    if total_seconds < 3600:
        return f"{total_seconds // 60} min"
    hours, rem = divmod(total_seconds, 3600)
    minutes = rem // 60
    return f"{hours}h {minutes}m" if minutes else f"{hours}h"


def format_gib(value):
    """Format an integer GiB size with thousands separators."""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return f"{value:,} GiB" if value > 0 else ""
    raw = str(value).strip()
    if raw.isdigit():
        parsed = int(raw)
        return f"{parsed:,} GiB" if parsed > 0 else ""
    return ""
