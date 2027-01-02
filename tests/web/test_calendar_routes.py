"""Tests for /events routes (calendar CRUD)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
import pytest_asyncio

from sidekick.calendar.base import CalendarInputError, RecurringEventError
from sidekick.calendar.chronary import MAX_EVENTS
from sidekick.web import make_app


@pytest.fixture
def calendar_provider():
    provider = MagicMock()
    provider.list_events.return_value = [
        {
            "id": "evt_1",
            "summary": "Dentist",
            "start": "2026-05-24T09:00:00-05:00",
            "end": "2026-05-24T10:00:00-05:00",
            "location": "Downtown",
            "description": "",
            "attendees": [],
        }
    ]
    provider.create_event.return_value = {
        "id": "evt_new",
        "summary": "Standup",
        "htmlLink": None,
    }
    provider.update_event.return_value = {"id": "evt_1", "summary": "Updated"}
    provider.delete_event.return_value = {"status": "deleted", "event_id": "evt_1"}
    return provider


@pytest.fixture
def cal_app(bot_data, calendar_provider):
    return make_app(bot_data=bot_data, calendar_provider=calendar_provider)


@pytest_asyncio.fixture
async def cal_client(aiohttp_client, cal_app):
    from .conftest import CsrfClient

    return CsrfClient(await aiohttp_client(cal_app))


@pytest.mark.asyncio
async def test_index_lists_upcoming_events(cal_client, calendar_provider):
    resp = await cal_client.get("/events")
    assert resp.status == 200
    body = await resp.text()
    assert "Dentist" in body
    calendar_provider.list_events.assert_called_once()
    args = calendar_provider.list_events.call_args.args[0]
    assert "start_date" in args and "end_date" in args


@pytest.mark.asyncio
async def test_each_row_can_fill_in_the_edit_form(cal_client, calendar_provider):
    calendar_provider.list_events.return_value[0]["summary"] = 'Ann\'s "big" <day>'
    body = await (await cal_client.get("/events")).text()
    assert 'data-event-id="evt_1"' in body
    # Passed as data, not pasted into the script.
    assert 'data-summary="Ann&#39;s &#34;big&#34; &lt;day&gt;"' in body


@pytest.mark.asyncio
async def test_index_respects_days_query(cal_client, calendar_provider):
    await cal_client.get("/events?days=7")
    args = calendar_provider.list_events.call_args.args[0]
    # 7 days inclusive => the date math is start..start+7
    assert args["start_date"] != args["end_date"]


@pytest.mark.asyncio
async def test_index_clamps_invalid_days_to_default(cal_client, calendar_provider):
    """Non-integer ``days`` falls back to 14 instead of 500'ing."""
    resp = await cal_client.get("/events?days=abc")
    assert resp.status == 200


@pytest.mark.asyncio
async def test_create_posts_required_fields(cal_client, calendar_provider):
    resp = await cal_client.post(
        "/events",
        data={
            "summary": "Standup",
            "start_datetime": "2026-05-25T09:00:00-05:00",
            "end_datetime": "2026-05-25T09:15:00-05:00",
            "location": "Zoom",
        },
        allow_redirects=False,
    )
    assert resp.status == 303
    assert resp.headers["Location"] == "/events"
    args = calendar_provider.create_event.call_args.args[0]
    assert args["summary"] == "Standup"
    assert args["location"] == "Zoom"


@pytest.mark.asyncio
async def test_create_rejects_missing_required(cal_client, calendar_provider):
    resp = await cal_client.post(
        "/events",
        data={"summary": ""},
        allow_redirects=False,
    )
    assert resp.status == 400
    calendar_provider.create_event.assert_not_called()


@pytest.mark.asyncio
async def test_update_passes_only_provided_fields(cal_client, calendar_provider):
    resp = await cal_client.post(
        "/events/evt_1",
        data={"summary": "New name"},
        allow_redirects=False,
    )
    assert resp.status == 303
    args = calendar_provider.update_event.call_args.args[0]
    assert args["event_id"] == "evt_1"
    assert args["summary"] == "New name"
    assert "description" not in args


@pytest.mark.asyncio
async def test_update_rejects_when_no_fields_provided(cal_client, calendar_provider):
    resp = await cal_client.post(
        "/events/evt_1",
        data={},
        allow_redirects=False,
    )
    assert resp.status == 400


@pytest.mark.asyncio
async def test_delete_calls_provider(cal_client, calendar_provider):
    resp = await cal_client.post("/events/evt_1/delete", allow_redirects=False)
    assert resp.status == 303
    calendar_provider.delete_event.assert_called_once_with({"event_id": "evt_1"})


@pytest.mark.asyncio
async def test_index_503s_without_provider(aiohttp_client, bot_data):
    """When no calendar provider is wired (e.g. CHRONARY_* missing), 503."""
    app = make_app(bot_data=bot_data)
    c = await aiohttp_client(app)
    resp = await c.get("/events")
    assert resp.status == 503


@pytest.mark.asyncio
async def test_index_renders_error_banner_when_provider_fails(cal_client, calendar_provider):
    """A live but-erroring provider shouldn't 500 — show the user what went wrong."""
    calendar_provider.list_events.side_effect = RuntimeError("Chronary 401")
    resp = await cal_client.get("/events")
    assert resp.status == 200
    body = await resp.text()
    assert "Chronary 401" in body
    # Body should still render the page chrome (no traceback page).
    assert "Calendar" in body


@pytest.mark.asyncio
async def test_create_502s_when_provider_fails(cal_client, calendar_provider):
    calendar_provider.create_event.side_effect = RuntimeError("Chronary 500")
    resp = await cal_client.post(
        "/events",
        data={
            "summary": "x",
            "start_datetime": "2026-05-25T09:00:00-05:00",
            "end_datetime": "2026-05-25T09:30:00-05:00",
        },
        allow_redirects=False,
    )
    assert resp.status == 502


@pytest.mark.asyncio
async def test_delete_502s_when_provider_fails(cal_client, calendar_provider):
    calendar_provider.delete_event.side_effect = RuntimeError("nope")
    resp = await cal_client.post("/events/evt_1/delete", allow_redirects=False)
    assert resp.status == 502


@pytest.mark.asyncio
async def test_index_shows_times_in_configured_timezone(cal_client, calendar_provider, monkeypatch):
    """The table shows local wall-clock times, not raw UTC strings."""
    monkeypatch.setenv("TIMEZONE", "America/Los_Angeles")
    calendar_provider.list_events.return_value = [
        {
            "id": "evt_k",
            "summary": "Kraken vs Canucks",
            "start": "2026-11-20T02:40:00Z",
            "end": "2026-11-20T05:40:00Z",
            "location": "",
        }
    ]
    body = await (await cal_client.get("/events")).text()
    assert "Thu Nov 19, 6:40 PM - 9:40 PM" in body
    assert "02:40:00Z" not in body
    assert "America/Los_Angeles" in body


@pytest.mark.asyncio
async def test_index_window_starts_on_users_today(cal_client, calendar_provider, monkeypatch):
    """At 8 PM Pacific it's already tomorrow in UTC; the window must still
    start on the user's date."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    monkeypatch.setenv("TIMEZONE", "America/Los_Angeles")
    fixed = datetime(2026, 11, 20, 4, 0, tzinfo=ZoneInfo("UTC"))  # 8 PM PT on Nov 19

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)

    monkeypatch.setattr("sidekick.web.handlers.calendar_routes.datetime", _FixedDatetime)
    await cal_client.get("/events?days=1")
    args = calendar_provider.list_events.call_args.args[0]
    assert args["start_date"] == "2026-11-19"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "call"),
    [
        (None, "list_events"),
        ("/events", "create_event"),
        ("/events/evt_1", "update_event"),
        ("/events/evt_1/delete", "delete_event"),
    ],
)
async def test_provider_errors_are_redacted(cal_client, calendar_provider, path, call):
    getattr(calendar_provider, call).side_effect = RuntimeError("rejected: Bearer FAKEVALUE")
    if path is None:
        resp = await cal_client.get("/events")
    else:
        event = {"summary": "x", "start_datetime": "a", "end_datetime": "b"}
        resp = await cal_client.post(path, data=event)
    shown = f"{resp.reason} {await resp.text()}"
    assert "Bearer [REDACTED]" in shown
    assert "FAKEVALUE" not in shown


@pytest.mark.asyncio
@pytest.mark.parametrize(("count", "truncated"), [(80, False), (MAX_EVENTS, True)])
async def test_index_shows_all_events_or_says_truncated(
    cal_client, calendar_provider, count, truncated
):
    calendar_provider.list_events.side_effect = lambda args: [
        {"id": f"evt_{i}", "summary": f"Event {i}.", "start": "2026-05-24T09:00:00-05:00"}
        for i in range(count)
    ][: args["max_results"]]
    body = await (await cal_client.get("/events?days=90")).text()
    assert f"Event {count - 1}." in body
    assert ("There may be more" in body) is truncated


@pytest.mark.asyncio
async def test_recurring_rows_delete_one_occurrence_or_the_series(cal_client, calendar_provider):
    calendar_provider.list_events.return_value[0]["occurrence_start"] = "2026-05-24T14:00:00Z"
    body = await (await cal_client.get("/events")).text()
    assert 'name="occurrence_start" value="2026-05-24T14:00:00Z"' in body
    assert "Delete this one" in body
    assert "Delete series" in body

    for data in ({"occurrence_start": "2026-05-24T14:00:00Z"}, {"whole_series": "true"}):
        await cal_client.post("/events/evt_1/delete", data=data, allow_redirects=False)
    assert [c.args[0] for c in calendar_provider.delete_event.call_args_list] == [
        {"event_id": "evt_1", "occurrence_start": "2026-05-24T14:00:00Z"},
        {"event_id": "evt_1", "whole_series": True},
    ]


@pytest.mark.asyncio
async def test_recurring_event_is_refused_with_409(cal_client, calendar_provider):
    calendar_provider.update_event.side_effect = RecurringEventError("is a recurring series")
    calendar_provider.delete_event.side_effect = RecurringEventError("is a recurring series")
    resp = await cal_client.post("/events/evt_1", data={"summary": "x"}, allow_redirects=False)
    assert resp.status == 409
    resp = await cal_client.post("/events/evt_1/delete", allow_redirects=False)
    assert resp.status == 409


@pytest.mark.asyncio
async def test_edit_form_can_change_a_whole_series(cal_client, calendar_provider):
    await cal_client.post(
        "/events/evt_1", data={"summary": "x", "whole_series": "true"}, allow_redirects=False
    )
    calendar_provider.update_event.assert_called_once_with(
        {"event_id": "evt_1", "summary": "x", "whole_series": True}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("make_error", "status"),
    [(lambda: CalendarInputError("bad date"), 400), (lambda: ValueError("unreadable"), 502)],
)
async def test_form_failure_says_whose_fault_it_was(
    cal_client, calendar_provider, make_error, status
):
    times = {"start_datetime": "2027-05-25T09:00", "end_datetime": "2027-05-25T10:00"}
    for method in ("create_event", "update_event", "delete_event"):
        getattr(calendar_provider, method).side_effect = make_error()
    for path, data in (
        ("/events", {"summary": "x", **times}),
        ("/events/evt_1", times),
        ("/events/evt_1/delete", {}),
    ):
        resp = await cal_client.post(path, data=data, allow_redirects=False)
        assert resp.status == status, path
