"""UTC time helpers.

All instants are integer epoch seconds.  Intervals are half-open: [start, end).
`None` as an end means "open ended" (+infinity).
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone


def parse_instant(value: str | int | datetime) -> int:
    """Parse an ISO-8601 instant (naive values are treated as UTC)."""
    if isinstance(value, bool):
        raise TypeError("bool is not a valid instant")
    if isinstance(value, int):
        return value
    if isinstance(value, datetime):
        dt = value
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    if not isinstance(value, str):
        raise TypeError(f"unsupported instant: {value!r}")
    text = value.strip()
    if not text:
        raise ValueError("empty instant")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # Accept a bare date as midnight UTC.
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        parsed_date = date.fromisoformat(text)
        dt = datetime.combine(parsed_date, time(0, 0), tzinfo=timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def parse_date(value: str | date) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip())


def day_bounds(value: str | date) -> tuple[int, int]:
    """Return [start_of_day, start_of_next_day) in UTC epoch seconds."""
    d = parse_date(value)
    start = datetime.combine(d, time(0, 0), tzinfo=timezone.utc)
    end = start + timedelta(days=1)
    return int(start.timestamp()), int(end.timestamp())


def instant_iso(ts: int | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_interval(start: int, end: int | None) -> str:
    return f"[{instant_iso(start)}, {instant_iso(end) if end is not None else 'inf'})"


def overlaps(a_start: int, a_end: int | None, b_start: int, b_end: int | None) -> bool:
    """Half-open interval intersection; None = +infinity."""
    if a_end is not None and a_end <= b_start:
        return False
    if b_end is not None and b_end <= a_start:
        return False
    return True


def contains(outer_start: int, outer_end: int | None,
             inner_start: int, inner_end: int | None) -> bool:
    """True when the inner half-open interval lies inside the outer one."""
    if inner_start < outer_start:
        return False
    if outer_end is None:
        return True
    if inner_end is None:
        return False
    return inner_end <= outer_end


def is_valid_range(start: int, end: int | None) -> bool:
    return end is None or end > start
