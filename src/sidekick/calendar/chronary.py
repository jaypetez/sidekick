"""Chronary.ai concrete CalendarProvider.

Replaces GoogleCalendarProvider. Maps the MCP tool surface
(list_events / create_event / update_event / delete_event) onto the
Chronary REST API via the official `chronary` Python SDK.

Bootstrap: the agent and default calendar must already exist. Run
`sidekick-init` once after setting CHRONARY_API_KEY — it creates them
and writes the IDs to ~/.config/sidekick/config.json (and prints them
so you can drop them into .env).

Known feature gaps vs Google Calendar:
- Recurring events: existing series are listed one occurrence at a time,
  but ``create_event`` can't make a series. Chronary can cancel a single
  occurrence; editing always applies to the whole series.
- `location` and `attendees`: not first-class fields. We stash them
  in the event's `metadata` dict so they round-trip via Chronary
  without data loss, and surface back on list/get.
"""

import logging
import os
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .. import runtime_config, timefmt
from .base import CalendarInputError, CalendarProvider, RecurringEventError

logger = logging.getLogger(__name__)

# list_events: default and hard cap on events returned, and the page size
# requested from the API while following pages.
DEFAULT_MAX_EVENTS = 100
MAX_EVENTS = 250
PAGE_SIZE = 100
# Chronary expands recurring series over at most 366 days per query. One day
# less leaves room for the offset between local and UTC day boundaries.
MAX_LIST_DAYS = 365
# Chronary can only filter on an event's start, so events already in progress
# when a window opens take a second query, this far back. Longer events are
# missed if they began before that.
ONGOING_LOOKBACK_DAYS = 31

# find_free_time: defaults, and bounds that keep one call (and its answer)
# small. The search window defaults to waking hours: "when am I free?"
# never means 3 AM.
DEFAULT_FREE_MINUTES = 30
DEFAULT_EARLIEST_HOUR = 8
DEFAULT_LATEST_HOUR = 20
MAX_FREE_DAYS = 14
MAX_FREE_WINDOWS = 50


def _to_utc_z(dt: datetime) -> str:
    """Format an aware datetime as ``YYYY-MM-DDTHH:MM:SSZ``.

    Chronary's events endpoint only accepts ``Z``-suffixed UTC timestamps;
    offset forms like ``-05:00`` or ``+00:00`` and naive forms are rejected
    with ``400 validation_error``. ``datetime.isoformat()`` emits the offset
    form even when the offset is zero, so we format explicitly.
    """
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_event_datetime(value: str, default_tz: str) -> str:
    """Normalize an ISO 8601 datetime string for the Chronary events API.

    Inputs can come from the LLM (typically ``-05:00`` offset form) or the
    web dashboard's HTML ``<input type="datetime-local">`` (naive form like
    ``2026-05-26T13:00``). Chronary only accepts ``Z``-suffix UTC, so we:

    * turn date-only strings (``YYYY-MM-DD``, no ``T``) into midnight UTC of
      that date, which is how Chronary writes all-day events (the caller sends
      ``all_day=True`` with them);
    * parse anything with a ``T``, attach ``default_tz`` if the value is
      naive, and re-emit as ``Z``-suffix UTC.
    """
    try:
        if "T" not in value:
            return f"{date.fromisoformat(value).isoformat()}T00:00:00Z"
        # ``fromisoformat`` accepts ``Z`` natively on 3.11+.
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=ZoneInfo(default_tz))
        return _to_utc_z(parsed)
    except (ValueError, OverflowError) as exc:
        raise _bad_date(value) from exc


def _bad_date(value: str) -> CalendarInputError:
    return CalendarInputError(
        f"not a valid date or time: {value!r} (use YYYY-MM-DD or YYYY-MM-DDTHH:MM)"
    )


class ChronaryProvider(CalendarProvider):
    def __init__(
        self,
        *,
        client: Any = None,
        agent_id: str | None = None,
        calendar_id: str | None = None,
        timezone: str | None = None,
        api_key: str | None = None,
    ) -> None:
        self.agent_id = agent_id or os.environ["CHRONARY_AGENT_ID"]
        self.calendar_id = calendar_id or os.environ["CHRONARY_CALENDAR_ID"]
        self.timezone = timezone or runtime_config.timezone_name()
        self.client = client if client is not None else _build_client(api_key)

    def list_events(self, args: dict[str, Any]) -> list[dict[str, Any]]:
        start_date = args["start_date"]
        end_date = args["end_date"]
        max_results = max(1, min(int(args.get("max_results") or DEFAULT_MAX_EVENTS), MAX_EVENTS))

        if (_parse_date(end_date) - _parse_date(start_date)).days >= MAX_LIST_DAYS:
            raise ValueError(f"list at most {MAX_LIST_DAYS} days at a time")

        tz = ZoneInfo(self.timezone)
        first = datetime.strptime(start_date, "%Y-%m-%d")
        last = datetime.strptime(end_date, "%Y-%m-%d")
        # Chronary filters on the start instant, and an all-day event starts at
        # midnight UTC of its date. West of UTC that is before local midnight,
        # so ask from whichever midnight comes first (one second early, since
        # the docs say "starting after") and drop other days' events below.
        midnights = (first.replace(tzinfo=tz), first.replace(tzinfo=UTC))
        # Counted back from the next midnight: where clocks go back at midnight,
        # 23:59:59 comes twice and would mean the first one.
        day_after = (last + timedelta(days=1)).replace(tzinfo=tz)
        events = self._events_where(
            lambda e: _starts_on(e, tz, first.date(), last.date()),
            start_after=min(midnights) - timedelta(seconds=1),
            start_before=day_after.astimezone(UTC) - timedelta(seconds=1),
            limit=max_results,
        )
        # Events already in progress come first, but only fill the room that is
        # left: they must not push out the ones that start in the window.
        room = max_results - len(events)
        if room > 0:
            ongoing = self._events_where(
                lambda e: _in_progress_on(e, tz, first.date()),
                start_after=min(midnights) - timedelta(days=ONGOING_LOOKBACK_DAYS),
                start_before=max(midnights),
            )
            events = ongoing[-room:] + events
        return [_event_to_dict(e, self.timezone) for e in events]

    def _events_where(
        self,
        keep: Callable[[Any], bool],
        *,
        start_after: datetime,
        start_before: datetime,
        limit: int | None = None,
    ) -> list[Any]:
        """Events starting between two instants that pass ``keep``, at most ``limit``."""

        # Use the calendar-scoped endpoint (``GET /v1/calendars/{cal}/events``)
        # so we see every event in the calendar, not just the subset the
        # agent itself scheduled. The agent-scoped endpoint
        # (``client.agents.events.list``) only returns events the agent owns;
        # events created via the dashboard's ``POST /events`` form go through
        # the calendar endpoint and never appear under the agent.
        #
        # The SDK returns one page (a ``SyncPager`` with ``data``/``total``);
        # follow ``offset`` until we have ``limit`` or everything. Taking
        # only the first page silently truncated "what's on this month?".
        # ``offset`` counts what the API sent, not what survived the day filter.
        #
        # ``expand`` turns a recurring series into its occurrences. Without it
        # the API returns one event per series, at the first occurrence only.
        events: list[Any] = []
        offset = 0
        while limit is None or len(events) < limit:
            result = self.client.events.list(
                self.calendar_id,
                start_after=_to_utc_z(start_after),
                start_before=_to_utc_z(start_before),
                limit=PAGE_SIZE,
                offset=offset or None,
                expand=True,
            )
            # Plain lists are accepted for the older test doubles.
            page = list(result.data) if hasattr(result, "data") else list(result)
            offset += len(page)
            events.extend(e for e in page if keep(e))
            total = _attr(result, "total")
            if not page or not isinstance(total, int) or offset >= total:
                break
        return events[:limit]

    def create_event(self, args: dict[str, Any]) -> dict[str, Any]:
        # Chronary's API rejects offset and naive datetime forms — normalize
        # to ``Z``-suffix UTC. Date-only strings (all-day events) become
        # midnight UTC of that date.
        metadata: dict[str, Any] = {}
        if args.get("location"):
            metadata["location"] = args["location"]
        if args.get("attendees"):
            metadata["attendees"] = list(args["attendees"])

        kwargs: dict[str, Any] = {
            "calendar_id": self.calendar_id,
            "title": args["summary"],
            "start_time": _normalize_event_datetime(args["start_datetime"], self.timezone),
            "end_time": _normalize_event_datetime(args["end_datetime"], self.timezone),
        }
        if "description" in args:
            kwargs["description"] = args["description"]
        if metadata:
            kwargs["metadata"] = metadata
        # Plain YYYY-MM-DD dates mean an all-day event.
        if _are_dates([args["start_datetime"], args["end_datetime"]]):
            kwargs["all_day"] = True

        event = self.client.events.create(**kwargs)
        return {
            "id": _attr(event, "id"),
            "summary": _attr(event, "title"),
            "htmlLink": _attr(event, "url") or _attr(event, "html_link"),
        }

    def update_event(self, args: dict[str, Any]) -> dict[str, Any]:
        event_id = args["event_id"]
        # Read it first: a PATCH always edits a whole recurring series, and
        # Chronary replaces ``metadata`` wholesale, so that needs merging.
        existing = self.client.events.get(calendar_id=self.calendar_id, event_id=event_id)
        if _is_series(existing):
            self._check_series_update(existing, args)
        kwargs: dict[str, Any] = {}
        if "summary" in args:
            kwargs["title"] = args["summary"]
        if "description" in args:
            kwargs["description"] = args["description"]
        times = [args[k] for k in ("start_datetime", "end_datetime") if k in args]
        if times:
            # Chronary keeps an event all-day (or timed) unless told otherwise,
            # and would snap new times on an all-day event to whole days.
            kwargs["all_day"] = self._all_day_for_update(event_id, times)
        if "start_datetime" in args:
            kwargs["start_time"] = _normalize_event_datetime(args["start_datetime"], self.timezone)
        if "end_datetime" in args:
            kwargs["end_time"] = _normalize_event_datetime(args["end_datetime"], self.timezone)
        if "location" in args or "attendees" in args:
            metadata = dict(_attr(existing, "metadata") or {})
            if "location" in args:
                metadata["location"] = args["location"]
            if "attendees" in args:
                metadata["attendees"] = list(args["attendees"])
            kwargs["metadata"] = metadata

        updated = self.client.events.update(
            calendar_id=self.calendar_id, event_id=event_id, **kwargs
        )
        result = _event_to_dict(updated, self.timezone)
        # Moving a series can undo cancellations of single occurrences.
        dropped = _attr(updated, "dropped_exdates")
        if isinstance(dropped, list) and dropped:
            result["dropped_cancellations"] = [_iso_utc(d) for d in dropped]
        return result

    def _check_series_update(self, series: Any, args: dict[str, Any]) -> None:
        """Refuse an edit of a recurring series that isn't clearly meant for all of it."""
        title = _attr(series, "title")
        if args.get("whole_series") is not True:
            raise RecurringEventError(
                f"'{title}' is a recurring series, and an edit changes every occurrence. "
                "Nothing was changed. To change one occurrence, delete it by its "
                "occurrence_start and create a new event. To change them all, set "
                "whole_series to true."
            )
        if "start_datetime" not in args and "end_datetime" not in args:
            return
        # The series starts at start_time, so a later occurrence's date here
        # would drop every occurrence before it.
        tz = ZoneInfo(self.timezone)
        all_day = bool(_attr(series, "all_day", False))
        old_start = _parse_instant(_attr(series, "start_time"))
        first_day = old_start.astimezone(UTC if all_day else tz).date()
        start, end = args.get("start_datetime"), args.get("end_datetime")
        if all_day and not all(_is_all_day_value(t) for t in (start, end) if t):
            # Chronary would snap the time to a whole day, maybe the next one.
            raise RecurringEventError(
                f"'{title}' is an all-day series, so give plain dates (YYYY-MM-DD), not times. "
                "Nothing was changed."
            )
        if not start or not end or _local_date(start[:10] if all_day else start, tz) != first_day:
            raise RecurringEventError(
                f"New times for the series '{title}' must be those of its first occurrence, "
                f"on {first_day.isoformat()}: give start_datetime and end_datetime for that "
                "date. Nothing was changed."
            )
        if all_day:
            return
        # The end of a later occurrence would stretch every one of them.
        new_length = _parse_instant(_normalize_event_datetime(end, self.timezone)) - _parse_instant(
            _normalize_event_datetime(start, self.timezone)
        )
        old_length = _parse_instant(_attr(series, "end_time")) - old_start
        if new_length > max(old_length, timedelta(days=1)):
            raise RecurringEventError(
                f"That end would make every occurrence of '{title}' last {new_length}. Give the "
                f"end of its first occurrence, on {first_day.isoformat()}. Nothing was changed."
            )

    def _all_day_for_update(self, event_id: str, times: list[str]) -> bool:
        """Whether an event given these new start/end values is all-day.

        Dates mean all-day and datetimes mean timed. Switching needs both ends:
        the one left out would keep a value that makes no sense any more.
        """
        all_day = _are_dates(times)
        as_listed = all(_is_utc_midnight(t) for t in times)
        if len(times) == 1 or as_listed:
            existing = self.client.events.get(calendar_id=self.calendar_id, event_id=event_id)
            was_all_day = bool(_attr(existing, "all_day", False))
            if was_all_day and as_listed:
                return True  # our own form for all-day events, sent back to us
            if len(times) == 1 and was_all_day != all_day:
                raise CalendarInputError(
                    "give both start_datetime and end_datetime to switch an event between "
                    "all-day and timed"
                )
        return all_day

    def delete_event(self, args: dict[str, Any]) -> dict[str, Any]:
        event_id = args["event_id"]
        occurrence_start = args.get("occurrence_start")
        whole_series = args.get("whole_series") is True
        if occurrence_start:
            if whole_series:
                raise RecurringEventError(
                    "Give either occurrence_start or whole_series, not both. Nothing was deleted."
                )
            if "T" not in occurrence_start:
                raise RecurringEventError(
                    "occurrence_start must be the exact value from the event list. "
                    "Nothing was deleted."
                )
            occurrence_start = _normalize_event_datetime(occurrence_start, self.timezone)
            self.client.events.delete(
                calendar_id=self.calendar_id, event_id=event_id, occurrence_start=occurrence_start
            )
            return {
                "status": "deleted",
                "event_id": event_id,
                "occurrence_start": occurrence_start,
            }
        if not whole_series:
            existing = self.client.events.get(calendar_id=self.calendar_id, event_id=event_id)
            if _is_series(existing):
                raise RecurringEventError(
                    f"'{_attr(existing, 'title')}' is a recurring series. Nothing was deleted. "
                    "To delete one occurrence, give its occurrence_start from the event list. "
                    "To delete them all, set whole_series to true."
                )
        self.client.events.delete(calendar_id=self.calendar_id, event_id=event_id)
        return {"status": "deleted", "event_id": event_id}

    def find_free_time(self, args: dict[str, Any]) -> dict[str, Any]:
        """Free windows of at least ``duration_minutes`` between two dates.

        Asks Chronary's calendar availability endpoint at its finest slot
        size (15 min), merges the touching slots back into continuous free
        windows, clips them to ``earliest_hour``-``latest_hour`` local time
        each day and to "not in the past", then keeps the ones long enough.
        Merging ourselves (rather than asking for ``duration=1h``)
        means any length works, not just Chronary's 15m..2h sizes.
        """
        tz = ZoneInfo(self.timezone)
        start_day = datetime.strptime(args["start_date"], "%Y-%m-%d").date()
        end_day = datetime.strptime(args.get("end_date") or args["start_date"], "%Y-%m-%d").date()
        if end_day < start_day:
            raise ValueError("end_date is before start_date")
        if (end_day - start_day).days >= MAX_FREE_DAYS:
            raise ValueError(f"search at most {MAX_FREE_DAYS} days at a time")
        duration = int(args.get("duration_minutes") or DEFAULT_FREE_MINUTES)
        if duration < 1:
            raise ValueError("duration_minutes must be positive")
        earliest = _hour_arg(args, "earliest_hour", DEFAULT_EARLIEST_HOUR)
        latest = _hour_arg(args, "latest_hour", DEFAULT_LATEST_HOUR)
        if latest <= earliest:
            raise ValueError("latest_hour must be after earliest_hour")

        range_start = datetime.combine(start_day, datetime.min.time(), tz)
        range_end = datetime.combine(end_day + timedelta(days=1), datetime.min.time(), tz)
        result = self.client.availability.get_calendar(
            self.calendar_id,
            start=_to_utc_z(range_start),
            end=_to_utc_z(range_end),
            duration="15m",
        )
        slots = sorted(
            (_parse_instant(_attr(s, "start")), _parse_instant(_attr(s, "end")))
            for s in (_attr(result, "slots") or [])
        )

        # Time hidden by a connected external calendar isn't in our event list.
        complete = (_attr(result, "availability_state") or "complete") == "complete" and not _attr(
            _attr(result, "sources"), "last_synced_at"
        )
        slots = self._move_all_day_events(slots, range_start, range_end, tz, complete=complete)

        # Compare and subtract in UTC: Python does arithmetic between two times
        # in the same zone by wall clock, which is an hour off across a DST change.
        not_before = max(range_start.astimezone(UTC), _now(tz).astimezone(UTC))
        windows: list[dict[str, Any]] = []
        for free_start, free_end in _merge(slots):
            for start, end in _clip_to_hours(free_start, free_end, tz, earliest, latest):
                start = max(start, not_before)
                if end - start < timedelta(minutes=duration):
                    continue
                windows.append(
                    {
                        "start": start.astimezone(tz).isoformat(timespec="minutes"),
                        "end": end.astimezone(tz).isoformat(timespec="minutes"),
                        "minutes": int((end - start).total_seconds() // 60),
                    }
                )
        answer: dict[str, Any] = {
            "timezone": self.timezone,
            "duration_minutes": duration,
            "hours": f"{earliest:02d}:00-{latest:02d}:00",
            "free": windows[:MAX_FREE_WINDOWS],
            "truncated": len(windows) > MAX_FREE_WINDOWS,
        }
        # When an external (synced) calendar is stale or failed, Chronary says
        # so: the slots may then look free when they aren't. Pass it on.
        state = _attr(result, "availability_state")
        if state and state != "complete":
            answer["availability_state"] = state
            answer["warnings"] = [
                str(_attr(w, "message", w)) for w in (_attr(result, "warnings") or [])
            ]
        return answer

    def _move_all_day_events(
        self,
        free: list[tuple[datetime, datetime]],
        range_start: datetime,
        range_end: datetime,
        tz: ZoneInfo,
        *,
        complete: bool,
    ) -> list[tuple[datetime, datetime]]:
        """Make all-day events block their day in ``tz`` instead of the UTC day.

        Chronary counts an all-day event as busy from midnight to midnight UTC.
        In Los Angeles that leaves the last 7-8 hours of the day off free and
        takes the same hours from the day before.
        """
        events = self._events_where(
            lambda e: _attr(e, "status") != "cancelled",
            start_after=range_start - timedelta(days=ONGOING_LOOKBACK_DAYS),
            start_before=range_end,
        )
        all_day: list[tuple[datetime, datetime]] = []
        timed: list[tuple[datetime, datetime]] = []
        for event in events:
            try:
                span = (
                    _parse_instant(_attr(event, "start_time")),
                    _parse_instant(_attr(event, "end_time")),
                )
            except ValueError:
                complete = False  # busy at a time we can't tell: give nothing back
                continue
            (all_day if _attr(event, "all_day", False) else timed).append(span)
        if not all_day:
            return free

        window = (range_start.astimezone(UTC), range_end.astimezone(UTC))
        if complete and self._free_time_is_events_only():
            hidden = [
                (max(start, window[0]), min(end, window[1]))
                for start, end in all_day
                if start < window[1] and end > window[0]
            ]
            free = _merge(sorted(free + _subtract(hidden, timed)))
        return _subtract(
            free, [(_local_midnight(s, tz), _local_midnight(e, tz)) for s, e in all_day]
        )

    def _free_time_is_events_only(self) -> bool:
        """True if nothing but the calendar's own events makes time busy.

        Buffers and working hours also do, so with those set the time that an
        all-day event wrongly hides can't be worked out from the events.
        """
        from chronary import ChronaryError, NotFoundError

        try:
            rules = self.client.calendars.get_availability_rules(self.calendar_id)
        except NotFoundError:
            return True  # no rules set
        except ChronaryError as exc:
            logger.warning("Could not read the calendar's availability rules: %s", exc)
            return False
        return not (
            _attr(rules, "buffer_before_minutes")
            or _attr(rules, "buffer_after_minutes")
            or _attr(rules, "working_hours")
        )


def _are_dates(times: list[str]) -> bool:
    """True if all of these are plain dates, False if all are date-times."""
    dates = "T" not in times[0]
    if any(("T" not in t) != dates for t in times):
        raise CalendarInputError(
            "start_datetime and end_datetime must both be dates (all-day) or both "
            "be date-times (timed)"
        )
    return dates


def _is_utc_midnight(value: str) -> bool:
    """Whether this is how ``list_events`` writes an all-day event's date."""
    return value.endswith(("T00:00:00Z", "T00:00:00+00:00"))


def _parse_date(value: str) -> date:
    return datetime.strptime(value, "%Y-%m-%d").date()


def _local_date(value: str, tz: ZoneInfo) -> date:
    """The local date of an ISO date or datetime given by the user."""
    try:
        dt = datetime.fromisoformat(value)
        return (dt.astimezone(tz) if dt.tzinfo is not None else dt).date()
    except (ValueError, OverflowError) as exc:
        raise _bad_date(value) from exc


def _is_all_day_value(value: str) -> bool:
    """A plain date, or a date the way ``list_events`` writes all-day events."""
    return "T" not in value or _is_utc_midnight(value)


def _is_series(event: Any) -> bool:
    rule = _attr(event, "recurrence_rule")
    return isinstance(rule, str) and bool(rule)


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    """SDK responses may be Pydantic models or plain dicts; tolerate both."""
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _iso_utc(value: Any) -> Any:
    """Coerce a Chronary datetime to a ``Z``-suffix UTC string for JSON output.

    The SDK returns ``start_time``/``end_time`` as aware ``datetime`` objects.
    Those would crash ``json.dumps`` at the MCP boundary (``mcp_server.py``)
    with ``Object of type datetime is not JSON serializable``, so we render
    them in the same ``Z``-UTC form the rest of this module standardizes on.
    Plain strings (older SDK versions and the test doubles) pass through
    untouched.
    """
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return _to_utc_z(value)
    return value


def _iso_local(value: Any, tz_name: str) -> Any:
    """Render a timed event's start/end in the user's timezone.

    Chronary returns UTC. Every consumer of these dicts (the LLM, the
    morning summary, the dashboard, the CLI) shows times to a person, and a
    raw UTC clock reads as the wrong time: a 6:40 PM Pacific game came out
    as "2:40 AM". Emitting ``2026-11-19T18:40:00-08:00`` keeps the instant
    exact while making the wall-clock part correct.
    """
    if isinstance(value, str) and "T" in value:
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    if not isinstance(value, datetime):
        return _iso_utc(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)  # Chronary's clock is UTC
    local = timefmt.to_local(value, tz_name)
    if local is None:
        return _iso_utc(value)
    return local.isoformat(timespec="seconds")


def _event_to_dict(event: Any, tz_name: str) -> dict[str, Any]:
    metadata = _attr(event, "metadata") or {}
    if not isinstance(metadata, dict):
        metadata = {}
    all_day = bool(_attr(event, "all_day", False))
    # All-day events are dates, not instants: shifting their midnight into
    # another zone would move them to the previous day.
    render = _iso_utc if all_day else (lambda v: _iso_local(v, tz_name))
    return {
        "id": _attr(event, "id"),
        "summary": _attr(event, "title", "(no title)"),
        "start": render(_attr(event, "start_time")),
        "end": render(_attr(event, "end_time")),
        "description": _attr(event, "description", ""),
        "location": metadata.get("location", ""),
        "attendees": metadata.get("attendees", []),
        # Lets the LLM tell holds/cancellations and recurring instances apart
        # from ordinary confirmed events, and render all-day events as such.
        "status": _attr(event, "status", "confirmed"),
        "all_day": all_day,
        "recurring_event_id": _attr(event, "recurring_event_id"),
        # Occurrences share the series' id; this is what tells them apart, and
        # what delete_event needs to cancel just one.
        "occurrence_start": _iso_utc(_attr(event, "original_start_time")),
    }


def _starts_on(event: Any, tz: ZoneInfo, first: date, last: date) -> bool:
    """Whether an event's start date is in ``first``..``last`` (inclusive).

    A timed event's date is the local one. An all-day event's date is the UTC
    date of its start: Chronary stores it as midnight UTC of the day it is on.
    """
    try:
        start = _parse_instant(_attr(event, "start_time"))
    except ValueError:
        return True  # unreadable start: show it rather than hide it
    zone = UTC if _attr(event, "all_day", False) else tz
    return first <= start.astimezone(zone).date() <= last


def _in_progress_on(event: Any, tz: ZoneInfo, day: date) -> bool:
    """Whether an event that started before ``day`` is still running when it begins."""
    zone = UTC if _attr(event, "all_day", False) else tz
    try:
        start = _parse_instant(_attr(event, "start_time")).astimezone(zone)
        end = _parse_instant(_attr(event, "end_time")).astimezone(zone)
    except ValueError:
        return False
    # An end at midnight is exclusive, for timed and all-day events alike.
    return start.date() < day and end > datetime(day.year, day.month, day.day, tzinfo=zone)


def _now(tz: ZoneInfo) -> datetime:
    """Seam for tests: the current time in ``tz``."""
    return datetime.now(tz)


def _hour_arg(args: dict[str, Any], name: str, default: int) -> int:
    value = args.get(name)
    hour = default if value is None else int(value)
    if not 0 <= hour <= 24:
        raise ValueError(f"{name} must be 0-24, got {hour}")
    return hour


def _parse_instant(value: Any) -> datetime:
    """A Chronary slot boundary (string or datetime) as a UTC datetime."""
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _merge(slots: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    """Join sorted slots that touch or overlap into continuous windows."""
    merged: list[tuple[datetime, datetime]] = []
    for start, end in slots:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _local_midnight(utc_midnight: datetime, tz: ZoneInfo) -> datetime:
    """Midnight in ``tz`` on the date of an all-day event's UTC bound, as UTC."""
    day = utc_midnight.date()
    return datetime(day.year, day.month, day.day, tzinfo=tz).astimezone(UTC)


def _subtract(
    windows: list[tuple[datetime, datetime]], busy: list[tuple[datetime, datetime]]
) -> list[tuple[datetime, datetime]]:
    """The parts of ``windows`` that no ``busy`` span covers."""
    for busy_start, busy_end in busy:
        windows = [
            piece
            for start, end in windows
            for piece in ((start, min(end, busy_start)), (max(start, busy_end), end))
            if piece[0] < piece[1]
        ]
    return windows


def _clip_to_hours(
    start: datetime, end: datetime, tz: ZoneInfo, earliest: int, latest: int
) -> list[tuple[datetime, datetime]]:
    """Split a free window by local day and keep only ``earliest``-``latest`` each day.

    The pieces are in UTC, so their lengths are elapsed time.
    """
    pieces: list[tuple[datetime, datetime]] = []
    day = start.astimezone(tz).date()
    last_day = end.astimezone(tz).date()
    while day <= last_day:
        midnight = datetime.combine(day, datetime.min.time(), tz)
        day_open = (midnight + timedelta(hours=earliest)).astimezone(UTC)
        day_close = (midnight + timedelta(hours=latest)).astimezone(UTC)
        lo, hi = max(start, day_open), min(end, day_close)
        if lo < hi:
            pieces.append((lo, hi))
        day += timedelta(days=1)
    return pieces


def _build_client(api_key: str | None) -> Any:
    """Lazy-import the chronary SDK so tests can run without it installed."""
    from chronary import Chronary

    return Chronary(api_key=(api_key or os.environ["CHRONARY_API_KEY"]).strip())
