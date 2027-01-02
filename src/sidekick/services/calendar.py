"""Calendar service functions.

Wrap :class:`ChronaryProvider` sync calls in ``run_sync``. Provider is
passed in so tests can substitute a mock without the real Chronary env
vars.

Module name is ``calendar`` because services live in their own package
— it doesn't shadow the stdlib ``calendar`` here the way the web
handler module would.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .. import runtime_config
from ..calendar.base import CalendarInputError
from ..calendar.chronary import MAX_EVENTS
from ..util import run_sync

UPDATABLE_FIELDS = ("summary", "description", "location", "start_datetime", "end_datetime")
CLEARABLE_FIELDS = ("description", "location")


def rejection_status(exc: Exception, *, existing_event: bool = False) -> int | None:
    """400 or 404 if the request was at fault, None if the calendar failed.

    ``existing_event`` says that the request named an event. Without one, "not
    found" is about the configured calendar, which the caller can't correct.
    """
    import chronary

    if isinstance(exc, CalendarInputError | chronary.BadRequestError):
        return 400
    if existing_event and isinstance(exc, chronary.NotFoundError):
        return 404
    return None


async def list_events(
    provider: Any, *, days: int = 14, max_results: int = MAX_EVENTS
) -> list[dict[str, Any]]:
    """List upcoming events in the next ``days`` days (clamped to 1..90).

    A list of ``max_results`` events may have been cut short.
    """
    days = max(1, min(days, 90))
    # "Today" in the user's timezone, not the server's (a container runs on
    # UTC, so evenings in the Americas would start the window a day late).
    start = datetime.now(ZoneInfo(runtime_config.timezone_name())).date()
    end = start + timedelta(days=days)
    events = await run_sync(
        provider.list_events,
        {
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "max_results": max_results,
        },
    )
    return list(events)


async def create_event(
    provider: Any,
    *,
    summary: str,
    start_datetime: str,
    end_datetime: str,
    description: str | None = None,
    location: str | None = None,
) -> dict[str, Any]:
    args: dict[str, Any] = {
        "summary": summary,
        "start_datetime": start_datetime,
        "end_datetime": end_datetime,
    }
    if description:
        args["description"] = description
    if location:
        args["location"] = location
    result = await run_sync(provider.create_event, args)
    return dict(result) if isinstance(result, dict) else {"result": result}


async def update_event(
    provider: Any, event_id: str, *, whole_series: bool = False, **fields: str
) -> dict[str, Any]:
    args: dict[str, Any] = {"event_id": event_id}
    if whole_series:
        args["whole_series"] = True
    for key in UPDATABLE_FIELDS:
        if key in fields:  # an empty string clears the field
            args[key] = fields[key]
    result = await run_sync(provider.update_event, args)
    return dict(result) if isinstance(result, dict) else {"result": result}


async def delete_event(
    provider: Any,
    event_id: str,
    *,
    occurrence_start: str | None = None,
    whole_series: bool = False,
) -> dict[str, Any]:
    args: dict[str, Any] = {"event_id": event_id}
    if occurrence_start:
        args["occurrence_start"] = occurrence_start
    if whole_series:
        args["whole_series"] = True
    result = await run_sync(provider.delete_event, args)
    return dict(result) if isinstance(result, dict) else {"result": result}
