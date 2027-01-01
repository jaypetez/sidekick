"""Tests for /events routes (calendar CRUD)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
import pytest_asyncio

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
