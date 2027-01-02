"""Calendar CRUD handlers.

Wraps ``ChronaryProvider`` calls in ``run_sync``. The provider is passed
in via ``app["calendar"]`` so tests can inject a mock without needing
the real Chronary env vars.

Module is named ``calendar_routes`` because ``calendar`` would shadow
the stdlib ``calendar`` module.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp_jinja2
from aiohttp import web

from ... import runtime_config, timefmt
from ...calendar.base import RecurringEventError
from ...calendar.chronary import MAX_EVENTS
from ...logging_setup import redact_error
from ...services import calendar as calendar_service
from ..helpers import read_form, run_sync

logger = logging.getLogger(__name__)


def _provider(request: web.Request) -> Any:
    provider = request.app.get("calendar")
    if provider is None:
        raise web.HTTPServiceUnavailable(reason="calendar provider not ready")
    return provider


def _failure(exc: Exception, what: str, *, existing_event: bool) -> web.HTTPException:
    """The reply to a change that failed: the caller's mistake, or the calendar's."""
    status = calendar_service.rejection_status(exc, existing_event=existing_event)
    if status is None:
        logger.error("%s failed", what, exc_info=exc)
        return web.HTTPBadGateway(reason=f"calendar provider error: {redact_error(exc)}")
    if status == 404:
        return web.HTTPNotFound(text=redact_error(exc))
    return web.HTTPBadRequest(text=redact_error(exc))


@aiohttp_jinja2.template("calendar/list.html")
async def index(request: web.Request) -> dict[str, Any]:
    """Show upcoming events. Default window: next 14 days."""
    provider = _provider(request)
    try:
        days = int(request.query.get("days", "14"))
    except ValueError:
        days = 14
    days = max(1, min(days, 90))

    tz_name = runtime_config.timezone_name()
    start = datetime.now(ZoneInfo(tz_name)).date()  # user's today, not the server's
    end = start + timedelta(days=days)
    try:
        events = await run_sync(
            provider.list_events,
            {
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "max_results": MAX_EVENTS,
            },
        )
    except Exception as exc:
        logger.exception("list_events failed")
        return {"events": [], "days": days, "error": redact_error(exc)}
    for event in events:
        event["when"] = timefmt.format_event_span(
            str(event.get("start") or ""),
            event.get("end"),
            tz_name,
            all_day=bool(event.get("all_day")),
        )
    return {
        "events": events,
        "days": days,
        "tz": tz_name,
        "error": None,
        # The provider stops at MAX_EVENTS without saying if there were more.
        "truncated": len(events) >= MAX_EVENTS,
    }


async def create(request: web.Request) -> web.Response:
    provider = _provider(request)
    form = await read_form(request)
    summary = str(form.get("summary", "")).strip()
    start_dt = str(form.get("start_datetime", "")).strip()
    end_dt = str(form.get("end_datetime", "")).strip()
    if not summary or not start_dt or not end_dt:
        raise web.HTTPBadRequest(reason="summary, start_datetime, end_datetime are required")

    args: dict[str, Any] = {
        "summary": summary,
        "start_datetime": start_dt,
        "end_datetime": end_dt,
    }
    description = str(form.get("description", "")).strip()
    location = str(form.get("location", "")).strip()
    if description:
        args["description"] = description
    if location:
        args["location"] = location

    try:
        await run_sync(provider.create_event, args)
    except Exception as exc:
        raise _failure(exc, "create_event", existing_event=False) from exc
    raise web.HTTPSeeOther(location="/events")


async def update(request: web.Request) -> web.Response:
    provider = _provider(request)
    event_id = request.match_info["id"]
    form = await read_form(request)

    args: dict[str, Any] = {"event_id": event_id}
    for key in ("summary", "description", "location", "start_datetime", "end_datetime"):
        value = str(form.get(key, "")).strip()
        if value:
            args[key] = value

    if len(args) == 1:  # only event_id — nothing to update
        raise web.HTTPBadRequest(reason="at least one field must be provided")
    if form.get("whole_series") == "true":
        args["whole_series"] = True

    try:
        await run_sync(provider.update_event, args)
    except RecurringEventError as exc:
        raise web.HTTPConflict(text=str(exc)) from exc
    except Exception as exc:
        raise _failure(exc, "update_event", existing_event=True) from exc
    raise web.HTTPSeeOther(location="/events")


async def delete(request: web.Request) -> web.Response:
    provider = _provider(request)
    event_id = request.match_info["id"]
    form = await read_form(request)
    args: dict[str, Any] = {"event_id": event_id}
    occurrence_start = str(form.get("occurrence_start", "")).strip()
    if occurrence_start:
        args["occurrence_start"] = occurrence_start
    if form.get("whole_series") == "true":
        args["whole_series"] = True
    try:
        await run_sync(provider.delete_event, args)
    except RecurringEventError as exc:
        raise web.HTTPConflict(text=str(exc)) from exc
    except Exception as exc:
        raise _failure(exc, "delete_event", existing_event=True) from exc
    raise web.HTTPSeeOther(location="/events")
