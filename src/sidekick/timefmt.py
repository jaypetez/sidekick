"""Render event times in the user's timezone.

Chronary stores and returns every timestamp in UTC (``...Z``). Anything shown
to a person, or handed to the LLM, must be converted to the configured
``TIMEZONE`` first: printing the UTC clock is how a 6:40 PM Pacific game turned
into "2:40 AM" in the morning summary.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


def to_local(value: str | datetime, tz_name: str) -> datetime | None:
    """Parse an ISO datetime (or take a ``datetime``) and convert it to ``tz_name``.

    Naive values are taken to already be in ``tz_name``. Returns ``None`` for
    date-only strings (all-day events) and anything unparseable.
    """
    tz = ZoneInfo(tz_name)
    if isinstance(value, datetime):
        dt = value
    else:
        if "T" not in value:
            return None
        try:
            dt = datetime.fromisoformat(value)  # accepts "Z" on 3.11+
        except ValueError:
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def clock(dt: datetime) -> str:
    """``6:40 PM`` (``%-I`` is GNU-only, so strip the leading zero by hand)."""
    return dt.strftime("%I:%M %p").lstrip("0")


def _date_part(value: str) -> datetime | None:
    """The date an ISO date or datetime is written with, ignoring any offset."""
    try:
        return datetime.strptime(value.split("T", 1)[0], "%Y-%m-%d")
    except ValueError:
        return None


def format_event_span(start: str, end: str | None, tz_name: str, *, all_day: bool = False) -> str:
    """Human-readable local span for a calendar row.

    ``Thu Nov 19, 6:40 PM - 9:40 PM``. When the end falls on another day it
    gets its own date. All-day or date-only events read as ``Thu Nov 19 (all
    day)``, or ``Thu Nov 19 - Sat Nov 21 (all day)`` when they cover several
    days: their ``end`` is exclusive, so the last day is the one before it.
    """
    start_dt = None if all_day else to_local(start, tz_name)
    if start_dt is None:
        first = _date_part(start)
        if first is None:
            return start
        text = first.strftime("%a %b %d")
        end_day = _date_part(end) if end else None
        if end_day is not None and end_day - first > timedelta(days=1):
            text += f" - {(end_day - timedelta(days=1)).strftime('%a %b %d')}"
        return f"{text} (all day)"
    text = f"{start_dt.strftime('%a %b %d')}, {clock(start_dt)}"
    end_dt = to_local(end, tz_name) if end else None
    if end_dt is not None:
        same_day = end_dt.date() == start_dt.date()
        text += (
            f" - {clock(end_dt)}"
            if same_day
            else f" - {end_dt.strftime('%a %b %d')}, {clock(end_dt)}"
        )
    return text
