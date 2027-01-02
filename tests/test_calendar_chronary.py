"""Tests for ChronaryProvider.

Uses a MagicMock chronary client — no real SDK calls.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from sidekick.calendar.base import RecurringEventError
from sidekick.calendar.chronary import ChronaryProvider


@pytest.fixture
def chronary_env(monkeypatch):
    monkeypatch.setenv("CHRONARY_API_KEY", "chr_ak_test")
    monkeypatch.setenv("CHRONARY_AGENT_ID", "agt_test")
    monkeypatch.setenv("CHRONARY_CALENDAR_ID", "cal_test")


def _make_provider(client=None, timezone="America/Chicago"):
    return ChronaryProvider(
        client=client or MagicMock(),
        agent_id="agt_test",
        calendar_id="cal_test",
        timezone=timezone,
    )


# -------------------------------------------------------------------
# list_events
# -------------------------------------------------------------------


def test_list_events_uses_timezone_for_boundaries():
    """Local-tz day boundaries must be converted to ``Z``-suffix UTC.

    Chronary's ``GET /v1/calendars/{id}/events`` rejects ISO 8601 forms with
    a numeric offset (``-07:00`` / ``+00:00``) and naive forms — only
    ``Z``-suffix UTC is accepted. So April 1 in LA (PDT, UTC-7) must map
    to ``2026-04-01T07:00:00Z`` .. ``2026-04-02T06:59:59Z``. The query starts
    earlier, just before midnight UTC, to reach all-day events.
    """
    client = MagicMock()
    client.events.list.return_value = []

    provider = _make_provider(client=client, timezone="America/Los_Angeles")
    provider.list_events({"start_date": "2026-04-01", "end_date": "2026-04-01"})

    kwargs = client.events.list.call_args_list[0].kwargs
    assert kwargs["start_after"] == "2026-03-31T23:59:59Z"
    assert kwargs["start_before"] == "2026-04-02T06:59:59Z"


def test_list_events_passes_calendar_id():
    """``list_events`` must hit the calendar-scoped endpoint so dashboard-
    created events are visible. Prior to this fix the provider used
    ``client.agents.events.list(agent_id, ...)`` and events created via
    ``POST /v1/calendars/{cal}/events`` (the create path) never appeared.
    """
    client = MagicMock()
    client.events.list.return_value = []

    provider = _make_provider(client=client)
    provider.list_events({"start_date": "2026-04-01", "end_date": "2026-04-02", "max_results": 50})

    assert client.events.list.call_args.args[0] == "cal_test"


def test_list_events_maps_response_to_dicts():
    client = MagicMock()
    client.events.list.return_value = [
        SimpleNamespace(
            id="evt_1",
            title="Team sync",
            start_time="2026-04-01T15:00:00-05:00",
            end_time="2026-04-01T16:00:00-05:00",
            description="Weekly",
            metadata={"location": "Room 4B"},
        ),
    ]
    provider = _make_provider(client=client)
    result = provider.list_events({"start_date": "2026-04-01", "end_date": "2026-04-01"})

    assert len(result) == 1
    e = result[0]
    assert e["id"] == "evt_1"
    assert e["summary"] == "Team sync"
    assert e["start"] == "2026-04-01T15:00:00-05:00"
    assert e["end"] == "2026-04-01T16:00:00-05:00"
    assert e["description"] == "Weekly"
    assert e["location"] == "Room 4B"


def test_list_events_unwraps_sync_pager():
    """Chronary SDK >=0.1.x returns a ``SyncPager`` whose entries live on ``.data``.

    The pager is not directly iterable, so the provider must unwrap it before
    mapping into plain dicts. Prior to this fix the ``/events`` page rendered a
    ``'SyncPager' object is not iterable`` error banner.
    """
    client = MagicMock()
    pager = SimpleNamespace(
        data=[
            SimpleNamespace(
                id="evt_2",
                title="Standup",
                start_time="2026-04-01T09:00:00-05:00",
                end_time="2026-04-01T09:15:00-05:00",
                description="",
                metadata=None,
            ),
        ],
    )
    client.events.list.return_value = pager
    provider = _make_provider(client=client)

    result = provider.list_events({"start_date": "2026-04-01", "end_date": "2026-04-01"})

    assert len(result) == 1
    assert result[0]["id"] == "evt_2"
    assert result[0]["summary"] == "Standup"


def test_list_events_serializes_datetime_fields_in_local_time():
    """The real Chronary SDK returns ``start_time``/``end_time`` as aware
    ``datetime`` objects, which crash ``json.dumps`` at the MCP boundary with
    ``Object of type datetime is not JSON serializable``. The provider must
    render them as strings, in the user's timezone, so the mapped event
    survives JSON serialization and reads as the right wall-clock time.
    """
    import json

    client = MagicMock()
    client.events.list.return_value = [
        SimpleNamespace(
            id="evt_3",
            title="Sync with Gautam",
            # aware datetimes, exactly as the SDK hands them back
            start_time=datetime(2026, 5, 29, 22, 0, 0, tzinfo=UTC),
            end_time=datetime(2026, 5, 29, 15, 30, 0, tzinfo=ZoneInfo("America/Los_Angeles")),
            description="",
            metadata=None,
        ),
    ]
    provider = _make_provider(client=client)
    result = provider.list_events({"start_date": "2026-05-29", "end_date": "2026-05-29"})

    e = result[0]
    # Provider timezone is America/Chicago (CDT, UTC-5 in May).
    assert e["start"] == "2026-05-29T17:00:00-05:00"
    # 15:30 PDT (UTC-7) -> 22:30 UTC -> 17:30 CDT
    assert e["end"] == "2026-05-29T17:30:00-05:00"
    # The whole result must be JSON-serializable (the original failure mode).
    json.dumps(result)


# -------------------------------------------------------------------
# create_event
# -------------------------------------------------------------------


def test_create_event_passes_required_fields():
    """Datetimes with a numeric offset must be normalized to ``Z``-suffix UTC."""
    client = MagicMock()
    client.events.create.return_value = SimpleNamespace(
        id="evt_new", title="Lunch", url=None, html_link=None
    )
    provider = _make_provider(client=client)

    result = provider.create_event(
        {
            "summary": "Lunch",
            "start_datetime": "2026-04-01T12:00:00-05:00",
            "end_datetime": "2026-04-01T13:00:00-05:00",
        }
    )

    kwargs = client.events.create.call_args.kwargs
    assert kwargs["calendar_id"] == "cal_test"
    assert kwargs["title"] == "Lunch"
    # 12:00 CDT (-05:00) == 17:00Z; 13:00 CDT == 18:00Z.
    assert kwargs["start_time"] == "2026-04-01T17:00:00Z"
    assert kwargs["end_time"] == "2026-04-01T18:00:00Z"
    assert "all_day" not in kwargs
    assert result["id"] == "evt_new"


def test_create_event_normalizes_naive_datetime_to_provider_tz():
    """The web dashboard's ``<input type="datetime-local">`` produces naive
    strings (``2026-04-01T12:00``). The provider must attach its configured
    timezone before converting to ``Z``-suffix UTC.
    """
    client = MagicMock()
    client.events.create.return_value = SimpleNamespace(id="evt_z", title="x")
    provider = _make_provider(client=client, timezone="America/Chicago")

    provider.create_event(
        {
            "summary": "x",
            "start_datetime": "2026-04-01T12:00",
            "end_datetime": "2026-04-01T13:00",
        }
    )

    kwargs = client.events.create.call_args.kwargs
    # April 1 in Chicago is CDT (UTC-5); 12:00 local == 17:00Z.
    assert kwargs["start_time"] == "2026-04-01T17:00:00Z"
    assert kwargs["end_time"] == "2026-04-01T18:00:00Z"


def test_create_event_passes_through_z_suffix_unchanged():
    """``Z``-suffix UTC input is already in the form Chronary wants."""
    client = MagicMock()
    client.events.create.return_value = SimpleNamespace(id="evt_z", title="x")
    provider = _make_provider(client=client)

    provider.create_event(
        {
            "summary": "x",
            "start_datetime": "2026-04-01T17:00:00Z",
            "end_datetime": "2026-04-01T18:00:00Z",
        }
    )

    kwargs = client.events.create.call_args.kwargs
    assert kwargs["start_time"] == "2026-04-01T17:00:00Z"
    assert kwargs["end_time"] == "2026-04-01T18:00:00Z"


def test_create_event_stashes_location_in_metadata():
    """Chronary has no `location` field — we use metadata."""
    client = MagicMock()
    client.events.create.return_value = SimpleNamespace(id="evt_x", title="X")
    provider = _make_provider(client=client)

    provider.create_event(
        {
            "summary": "Lunch",
            "start_datetime": "2026-04-01T12:00:00-05:00",
            "end_datetime": "2026-04-01T13:00:00-05:00",
            "location": "Cafe Bistro",
            "attendees": ["a@example.com", "b@example.com"],
        }
    )

    kwargs = client.events.create.call_args.kwargs
    assert kwargs["metadata"] == {
        "location": "Cafe Bistro",
        "attendees": ["a@example.com", "b@example.com"],
    }


def test_create_event_all_day_flag():
    """All-day events (no T in datetime) set all_day=True."""
    client = MagicMock()
    client.events.create.return_value = SimpleNamespace(id="evt_holiday", title="Holiday")
    provider = _make_provider(client=client)

    provider.create_event(
        {
            "summary": "Holiday",
            "start_datetime": "2026-12-25",
            "end_datetime": "2026-12-26",
        }
    )

    kwargs = client.events.create.call_args.kwargs
    assert kwargs["all_day"] is True
    # The API schema asks for a date-time, not a bare date.
    assert kwargs["start_time"] == "2026-12-25T00:00:00Z"
    assert kwargs["end_time"] == "2026-12-26T00:00:00Z"


# -------------------------------------------------------------------
# update_event
# -------------------------------------------------------------------


def test_update_event_partial_fields():
    client = MagicMock()
    client.events.update.return_value = SimpleNamespace(
        id="evt_1",
        title="New title",
        start_time="2026-04-01T15:00:00-05:00",
        end_time="2026-04-01T16:00:00-05:00",
        description="d",
        metadata={},
    )
    provider = _make_provider(client=client)
    provider.update_event({"event_id": "evt_1", "summary": "New title"})

    kwargs = client.events.update.call_args.kwargs
    assert kwargs["calendar_id"] == "cal_test"
    assert kwargs["event_id"] == "evt_1"
    assert kwargs["title"] == "New title"
    # Fields not provided are not in the patch
    assert "start_time" not in kwargs
    assert "metadata" not in kwargs


def test_update_event_with_location_merges_metadata():
    """Updating location must read existing metadata and merge."""
    client = MagicMock()
    client.events.get.return_value = SimpleNamespace(metadata={"attendees": ["a@x"]})
    client.events.update.return_value = SimpleNamespace(
        id="evt_1",
        title="t",
        start_time="s",
        end_time="e",
        description="d",
        metadata={},
    )
    provider = _make_provider(client=client)
    provider.update_event({"event_id": "evt_1", "location": "New Room"})

    kwargs = client.events.update.call_args.kwargs
    assert kwargs["metadata"] == {
        "attendees": ["a@x"],
        "location": "New Room",
    }


def test_update_event_normalizes_datetimes_to_z():
    """``update_event`` shares ``create_event``'s Chronary constraint."""
    client = MagicMock()
    client.events.update.return_value = SimpleNamespace(
        id="evt_1",
        title="t",
        start_time="s",
        end_time="e",
        description="d",
        metadata={},
    )
    provider = _make_provider(client=client, timezone="America/Chicago")
    provider.update_event(
        {
            "event_id": "evt_1",
            "start_datetime": "2026-04-01T12:00",  # naive (dashboard form)
            "end_datetime": "2026-04-01T13:00:00-05:00",  # offset form (LLM)
        }
    )

    kwargs = client.events.update.call_args.kwargs
    assert kwargs["start_time"] == "2026-04-01T17:00:00Z"
    assert kwargs["end_time"] == "2026-04-01T18:00:00Z"


def _update_kwargs(args, *, existing=None, timezone="America/Los_Angeles"):
    client = MagicMock()
    client.events.get.return_value = existing
    client.events.update.return_value = {"id": "evt_1", "title": "t"}
    provider = _make_provider(client=client, timezone=timezone)
    provider.update_event({"event_id": "evt_1", **args})
    return client.events.update.call_args.kwargs


def test_update_turns_an_all_day_event_into_a_timed_one():
    """Without ``all_day=False`` the event stayed all-day, and 6 PM Pacific
    (02:00 UTC) snapped to the next day."""
    kwargs = _update_kwargs(
        {
            "start_datetime": "2026-11-19T18:00:00-08:00",
            "end_datetime": "2026-11-19T19:00:00-08:00",
        }
    )
    assert kwargs["all_day"] is False
    assert kwargs["start_time"] == "2026-11-20T02:00:00Z"
    assert kwargs["end_time"] == "2026-11-20T03:00:00Z"


def test_update_turns_a_timed_event_into_an_all_day_one():
    kwargs = _update_kwargs({"start_datetime": "2026-11-19", "end_datetime": "2026-11-20"})
    assert kwargs["all_day"] is True
    assert kwargs["start_time"] == "2026-11-19T00:00:00Z"
    assert kwargs["end_time"] == "2026-11-20T00:00:00Z"


@pytest.mark.parametrize(
    ("end", "all_day"), [("2026-11-21", True), ("2026-11-19T20:00:00-08:00", False)]
)
def test_update_can_move_one_end_without_switching_kind(end, all_day):
    kwargs = _update_kwargs({"end_datetime": end}, existing={"all_day": all_day})
    assert kwargs["all_day"] is all_day
    assert "start_time" not in kwargs


@pytest.mark.parametrize(
    ("args", "was_all_day"),
    [
        ({"end_datetime": "2026-11-19T19:00:00-08:00"}, True),
        ({"start_datetime": "2026-11-19"}, False),
        ({"start_datetime": "2026-11-19", "end_datetime": "2026-11-19T19:00:00-08:00"}, False),
    ],
)
def test_update_refuses_half_a_switch(args, was_all_day):
    with pytest.raises(ValueError, match="both"):
        _update_kwargs(args, existing={"all_day": was_all_day})


@pytest.mark.parametrize(
    "times",
    [
        {"start_datetime": "2026-11-20T00:00:00Z", "end_datetime": "2026-11-21T00:00:00Z"},
        {"end_datetime": "2026-11-21T00:00:00Z"},
    ],
)
def test_update_accepts_all_day_times_in_the_listed_form(times):
    """list_events writes all-day dates as midnight UTC; sending those back
    must not turn the event into a timed one on the previous evening."""
    kwargs = _update_kwargs(times, existing={"all_day": True})
    assert kwargs["all_day"] is True
    assert kwargs["end_time"] == "2026-11-21T00:00:00Z"


def test_update_to_utc_midnight_keeps_a_timed_event_timed():
    kwargs = _update_kwargs(
        {"start_datetime": "2026-11-20T00:00:00Z", "end_datetime": "2026-11-21T00:00:00Z"},
        existing={"all_day": False},
    )
    assert kwargs["all_day"] is False


def test_create_refuses_a_date_mixed_with_a_datetime():
    client = MagicMock()
    with pytest.raises(ValueError, match="both"):
        _make_provider(client=client).create_event(
            {
                "summary": "Trip",
                "start_datetime": "2026-11-19T18:00:00-08:00",
                "end_datetime": "2026-11-21",
            }
        )
    client.events.create.assert_not_called()


def test_update_without_times_leaves_all_day_alone():
    assert "all_day" not in _update_kwargs({"summary": "New"})


# -------------------------------------------------------------------
# delete_event
# -------------------------------------------------------------------


def test_delete_event_calls_sdk_and_returns_status():
    client = MagicMock()
    provider = _make_provider(client=client)
    result = provider.delete_event({"event_id": "evt_99"})

    client.events.delete.assert_called_once_with(calendar_id="cal_test", event_id="evt_99")
    assert result == {"status": "deleted", "event_id": "evt_99"}


# -------------------------------------------------------------------
# Recurring series
# -------------------------------------------------------------------


def _series_provider(**overrides):
    """A weekly class, Tuesdays 4 PM Pacific, that began on Nov 3."""
    series = {
        "id": "evt_class",
        "title": "Pottery",
        "start_time": "2026-11-04T00:00:00Z",
        "end_time": "2026-11-04T01:30:00Z",
        "recurrence_rule": "FREQ=WEEKLY",
        **overrides,
    }
    client = MagicMock()
    client.events.get.return_value = series
    client.events.update.return_value = series
    return _make_provider(client=client, timezone="America/Los_Angeles"), client


def test_list_events_expands_recurring_series():
    provider, client = _series_provider()
    client.events.list.return_value = [
        {
            "id": "evt_class",
            "title": "Pottery",
            "start_time": "2026-11-18T01:00:00Z",  # moved an hour later
            "end_time": "2026-11-18T02:30:00Z",
            "recurring_event_id": "evt_class",
            "original_start_time": datetime(2026, 11, 18, tzinfo=UTC),
        },
        {"id": "evt_1", "title": "Lunch", "start_time": "2026-11-18T01:00:00Z"},
    ]

    occurrence, single = provider.list_events(
        {"start_date": "2026-11-17", "end_date": "2026-11-17"}
    )

    assert client.events.list.call_args.kwargs["expand"] is True
    assert occurrence["recurring_event_id"] == "evt_class"
    assert occurrence["occurrence_start"] == "2026-11-18T00:00:00Z"
    assert single["occurrence_start"] is None


def test_list_events_stays_within_the_expansion_limit():
    """Chronary expands at most 366 days; the widest range we send must fit."""
    provider, client = _series_provider()
    client.events.list.return_value = []

    provider.list_events({"start_date": "2026-01-01", "end_date": "2026-12-31"})
    kwargs = client.events.list.call_args_list[0].kwargs
    span = datetime.fromisoformat(kwargs["start_before"]) - datetime.fromisoformat(
        kwargs["start_after"]
    )
    assert span <= timedelta(days=366)

    client.events.list.reset_mock()
    with pytest.raises(ValueError, match="365 days"):
        provider.list_events({"start_date": "2026-01-01", "end_date": "2027-01-01"})
    client.events.list.assert_not_called()


@pytest.mark.parametrize("extra", [{}, {"whole_series": False}, {"whole_series": "false"}])
def test_delete_refuses_a_series_unless_told_which_part(extra):
    provider, client = _series_provider()
    with pytest.raises(RecurringEventError, match="recurring series"):
        provider.delete_event({"event_id": "evt_class", **extra})
    client.events.delete.assert_not_called()


def test_delete_one_occurrence():
    provider, client = _series_provider()
    result = provider.delete_event(
        {"event_id": "evt_class", "occurrence_start": "2026-11-17T16:00:00-08:00"}
    )
    client.events.delete.assert_called_once_with(
        calendar_id="cal_test", event_id="evt_class", occurrence_start="2026-11-18T00:00:00Z"
    )
    assert result["occurrence_start"] == "2026-11-18T00:00:00Z"


def test_delete_whole_series_when_asked():
    provider, client = _series_provider()
    provider.delete_event({"event_id": "evt_class", "whole_series": True})
    client.events.delete.assert_called_once_with(calendar_id="cal_test", event_id="evt_class")


@pytest.mark.parametrize(
    "extra",
    [
        {"occurrence_start": "2026-11-17"},  # a date doesn't identify an occurrence
        {"occurrence_start": "2026-11-18T00:00:00Z", "whole_series": True},
    ],
)
def test_delete_refuses_unclear_occurrences(extra):
    provider, client = _series_provider()
    with pytest.raises(RecurringEventError):
        provider.delete_event({"event_id": "evt_class", **extra})
    client.events.delete.assert_not_called()


def test_update_refuses_a_series_unless_told_to_change_all_of_it():
    provider, client = _series_provider()
    with pytest.raises(RecurringEventError, match="every occurrence"):
        provider.update_event({"event_id": "evt_class", "summary": "Ceramics"})
    client.events.update.assert_not_called()

    provider.update_event({"event_id": "evt_class", "summary": "Ceramics", "whole_series": True})
    client.events.update.assert_called_once_with(
        calendar_id="cal_test", event_id="evt_class", title="Ceramics"
    )


@pytest.mark.parametrize(
    "times",
    [
        # A later occurrence's date would drop the occurrences before it.
        {"start_datetime": "2026-11-17T17:00", "end_datetime": "2026-11-17T18:30"},
        # Without an end, the old one would stay behind.
        {"start_datetime": "2026-11-03T17:00"},
        # A later occurrence's end would make every occurrence two weeks long.
        {"start_datetime": "2026-11-03T17:00", "end_datetime": "2026-11-17T18:30"},
        # An end alone could stretch the first occurrence over weeks.
        {"end_datetime": "2026-11-17T18:30"},
    ],
)
def test_update_refuses_series_times_off_the_first_occurrence(times):
    provider, client = _series_provider()
    with pytest.raises(RecurringEventError, match="2026-11-03"):
        provider.update_event({"event_id": "evt_class", "whole_series": True, **times})
    client.events.update.assert_not_called()


def test_update_moves_a_whole_series_from_its_first_occurrence():
    provider, client = _series_provider()
    provider.update_event(
        {
            "event_id": "evt_class",
            "whole_series": True,
            "start_datetime": "2026-11-03T17:00:00-08:00",
            "end_datetime": "2026-11-03T18:30:00-08:00",
        }
    )
    kwargs = client.events.update.call_args.kwargs
    assert kwargs["start_time"] == "2026-11-04T01:00:00Z"
    assert kwargs["end_time"] == "2026-11-04T02:30:00Z"


def test_update_reports_cancellations_that_moving_a_series_undid():
    provider, client = _series_provider(dropped_exdates=["2026-11-11T00:00:00Z"])
    result = provider.update_event(
        {"event_id": "evt_class", "whole_series": True, "summary": "Ceramics"}
    )
    assert result["dropped_cancellations"] == ["2026-11-11T00:00:00Z"]


ALL_DAY_SERIES = {
    "start_time": "2026-11-03T00:00:00Z",
    "end_time": "2026-11-04T00:00:00Z",
    "all_day": True,
}


@pytest.mark.parametrize("suffix", ["", "T00:00:00Z"])  # as typed, and as list_events writes it
def test_update_all_day_series_compares_dates_in_utc(suffix):
    provider, client = _series_provider(**ALL_DAY_SERIES)
    provider.update_event(
        {
            "event_id": "evt_class",
            "whole_series": True,
            "start_datetime": f"2026-11-03{suffix}",
            "end_datetime": f"2026-11-05{suffix}",
        }
    )
    assert client.events.update.call_args.kwargs["start_time"].startswith("2026-11-03")


def test_update_refuses_times_on_an_all_day_series():
    """Snapped to whole days, 6 PM Pacific on Nov 3 would become Nov 4."""
    provider, client = _series_provider(**ALL_DAY_SERIES)
    with pytest.raises(RecurringEventError, match="all-day series"):
        provider.update_event(
            {
                "event_id": "evt_class",
                "whole_series": True,
                "start_datetime": "2026-11-03T18:00:00-08:00",
                "end_datetime": "2026-11-03T19:00:00-08:00",
            }
        )
    client.events.update.assert_not_called()


# -------------------------------------------------------------------
# Env-based construction
# -------------------------------------------------------------------


def test_init_reads_ids_from_env(chronary_env):
    """Without explicit args, IDs come from env."""
    provider = ChronaryProvider(client=MagicMock())
    assert provider.agent_id == "agt_test"
    assert provider.calendar_id == "cal_test"


# -------------------------------------------------------------------
# Event times are reported in the user's timezone (regression)
# -------------------------------------------------------------------


def test_evening_event_reported_in_local_time_not_utc():
    """A 6:40 PM Pacific game is 02:40 UTC the next day. Chronary returns the
    UTC form; the provider must hand back the local wall-clock time, or the
    morning summary prints "2:40 AM"."""
    client = MagicMock()
    client.events.list.return_value = [
        {
            "id": "evt_kraken",
            "title": "Kraken vs Canucks",
            "start_time": "2026-11-20T02:40:00Z",
            "end_time": "2026-11-20T05:40:00Z",
        }
    ]
    provider = _make_provider(client=client, timezone="America/Los_Angeles")
    [e] = provider.list_events({"start_date": "2026-11-19", "end_date": "2026-11-19"})
    assert e["start"] == "2026-11-19T18:40:00-08:00"
    assert e["end"] == "2026-11-19T21:40:00-08:00"


def test_naive_chronary_datetime_is_treated_as_utc():
    client = MagicMock()
    client.events.list.return_value = [
        SimpleNamespace(
            id="e",
            title="t",
            start_time=datetime(2026, 11, 20, 2, 40),
            end_time=None,
            metadata=None,
        )
    ]
    provider = _make_provider(client=client, timezone="America/Los_Angeles")
    [e] = provider.list_events({"start_date": "2026-11-19", "end_date": "2026-11-19"})
    assert e["start"] == "2026-11-19T18:40:00-08:00"


def test_all_day_event_dates_are_not_shifted():
    """All-day events are dates: converting midnight UTC to Pacific would move
    them to the previous afternoon."""
    client = MagicMock()
    client.events.list.return_value = [
        {
            "id": "evt_bday",
            "title": "Birthday",
            "start_time": "2026-11-19T00:00:00Z",
            "end_time": "2026-11-20T00:00:00Z",
            "all_day": True,
        }
    ]
    provider = _make_provider(client=client, timezone="America/Los_Angeles")
    [e] = provider.list_events({"start_date": "2026-11-19", "end_date": "2026-11-19"})
    assert e["start"] == "2026-11-19T00:00:00Z"
    assert e["all_day"] is True


def test_api_key_whitespace_is_stripped(monkeypatch):
    import sys

    from sidekick.calendar.chronary import _build_client

    fake = SimpleNamespace(Chronary=MagicMock())
    monkeypatch.setitem(sys.modules, "chronary", fake)
    monkeypatch.setenv("CHRONARY_API_KEY", " fake-key ")
    _build_client(None)
    fake.Chronary.assert_called_once_with(api_key="fake-key")


# -------------------------------------------------------------------
# list_events returns exactly the requested local dates
# -------------------------------------------------------------------


def _windowed_client(events, *, strict):
    """A client that filters on start time and pages, as Chronary's docs say.

    The docs don't say whether a start equal to a bound matches, so tests run
    with both readings (``strict``).
    """
    client = MagicMock()

    def parse(value):
        return datetime.fromisoformat(value)

    def list_page(calendar_id, *, start_after, start_before, limit, offset=None, **_):
        lo, hi = parse(start_after), parse(start_before)
        rows = [
            e
            for e in sorted(events, key=lambda e: e["start_time"])
            if (lo < parse(e["start_time"]) < hi if strict else lo <= parse(e["start_time"]) <= hi)
        ]
        begin = offset or 0
        return SimpleNamespace(data=rows[begin : begin + limit], total=len(rows))

    client.events.list.side_effect = list_page
    return client


def _raw_event(event_id, start, *, all_day=False):
    return {"id": event_id, "title": event_id, "start_time": start, "all_day": all_day}


def _ids(provider, start, end, **extra):
    return [e["id"] for e in provider.list_events({"start_date": start, "end_date": end, **extra})]


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize(
    "timezone",
    [
        "Pacific/Pago_Pago",  # UTC-11
        "America/Los_Angeles",
        "America/Chicago",
        "UTC",
        "Europe/Berlin",
        "Asia/Tokyo",
        "Pacific/Kiritimati",  # UTC+14
    ],
)
def test_all_day_events_are_listed_on_their_own_date_only(timezone, strict):
    events = [_raw_event(f"nov{d}", f"2026-11-{d}T00:00:00Z", all_day=True) for d in range(17, 23)]
    provider = _make_provider(client=_windowed_client(events, strict=strict), timezone=timezone)

    assert _ids(provider, "2026-11-19", "2026-11-19") == ["nov19"]
    assert _ids(provider, "2026-11-18", "2026-11-20") == ["nov18", "nov19", "nov20"]


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("timezone", ["America/Los_Angeles", "UTC", "Asia/Tokyo"])
def test_timed_events_are_listed_on_their_local_date_only(timezone, strict):
    tz = ZoneInfo(timezone)

    def at(*when):
        return datetime(2026, 11, *when, tzinfo=tz).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    events = [
        _raw_event("evening before", at(18, 23, 59)),
        _raw_event("midnight", at(19, 0, 0)),
        _raw_event("late", at(19, 23, 59)),
        _raw_event("next midnight", at(20, 0, 0)),
    ]
    provider = _make_provider(client=_windowed_client(events, strict=strict), timezone=timezone)

    assert _ids(provider, "2026-11-19", "2026-11-19") == ["midnight", "late"]


def test_events_dropped_from_the_window_do_not_count_as_results():
    """The widened query also returns the previous evening. Those events must
    not use up ``max_results`` or shift the page offset."""
    evening = [_raw_event(f"prev{i}", f"2026-11-19T01:{i // 2:02d}:{i % 2}0Z") for i in range(120)]
    day = [_raw_event(f"day{i}", f"2026-11-19T18:{i:02d}:00Z") for i in range(30)]
    client = _windowed_client(evening + day, strict=False)
    provider = _make_provider(client=client, timezone="America/Los_Angeles")

    assert _ids(provider, "2026-11-19", "2026-11-19") == [e["id"] for e in day]
    assert _ids(provider, "2026-11-19", "2026-11-19", max_results=1) == ["day0"]


# -------------------------------------------------------------------
# Events already in progress when the window opens
# -------------------------------------------------------------------


def _span(event_id, start, end, *, all_day=False):
    return {**_raw_event(event_id, start, all_day=all_day), "end_time": end}


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("timezone", ["America/Los_Angeles", "UTC", "Asia/Tokyo"])
def test_events_in_progress_are_listed_once(timezone, strict):
    events = [
        # All-day ends are exclusive: this one covers Nov 16 to 18.
        _span("vacation", "2026-11-16T00:00:00Z", "2026-11-19T00:00:00Z", all_day=True),
        _span("conference", "2026-11-16T12:00:00Z", "2026-11-20T12:00:00Z"),
        _span("over", "2026-11-16T12:00:00Z", "2026-11-16T13:00:00Z"),
        _span("today", "2026-11-18T12:00:00Z", "2026-11-18T13:00:00Z"),
    ]
    provider = _make_provider(client=_windowed_client(events, strict=strict), timezone=timezone)

    assert _ids(provider, "2026-11-18", "2026-11-18") == ["vacation", "conference", "today"]
    assert _ids(provider, "2026-11-19", "2026-11-19") == ["conference"]
    assert _ids(provider, "2026-11-16", "2026-11-18") == [
        "vacation",
        "conference",
        "over",
        "today",
    ]


def test_event_ending_at_midnight_is_over():
    events = [_span("party", "2026-11-18T20:00:00Z", "2026-11-19T00:00:00Z")]
    provider = _make_provider(client=_windowed_client(events, strict=False), timezone="UTC")
    assert _ids(provider, "2026-11-19", "2026-11-19") == []


def test_events_in_progress_do_not_push_out_the_windows_own():
    trips = [_span(f"trip{i}", f"2026-11-1{i}T00:00:00Z", "2026-12-01T00:00:00Z") for i in range(3)]
    day = [_span(f"day{i}", f"2026-11-19T1{i}:00:00Z", "2026-11-19T20:00:00Z") for i in range(3)]
    client = _windowed_client(trips + day, strict=False)
    provider = _make_provider(client=client, timezone="UTC")

    assert _ids(provider, "2026-11-19", "2026-11-19", max_results=4) == [
        "trip2",
        "day0",
        "day1",
        "day2",
    ]
    client.events.list.reset_mock()
    assert _ids(provider, "2026-11-19", "2026-11-19", max_results=3) == ["day0", "day1", "day2"]
    client.events.list.assert_called_once()


@pytest.mark.parametrize(
    ("day", "last_second"),
    [
        ("2027-04-03", "2027-04-04T03:59:59Z"),  # clocks go back at midnight: 23:00 comes twice
        ("2027-09-04", "2027-09-05T03:59:59Z"),  # and forward: the next day starts at 01:00
        ("2027-06-01", "2027-06-02T03:59:59Z"),
    ],
)
def test_list_events_reaches_the_real_end_of_the_day(day, last_second):
    client = MagicMock()
    client.events.list.return_value = []
    provider = _make_provider(client=client, timezone="America/Santiago")

    provider.list_events({"start_date": day, "end_date": day})

    assert client.events.list.call_args_list[0].kwargs["start_before"] == last_second
