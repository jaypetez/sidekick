"""Tests for /api/events endpoints."""

from __future__ import annotations

from unittest.mock import MagicMock

import chronary
import httpx
import pytest
import pytest_asyncio

from sidekick.calendar.base import RecurringEventError
from sidekick.calendar.chronary import MAX_EVENTS, ChronaryProvider
from sidekick.web import make_app

from .conftest import CsrfClient


@pytest.fixture
def calendar_provider():
    provider = MagicMock()
    provider.list_events.return_value = [
        {"id": "evt_1", "summary": "Dentist", "start": "2026-05-24T09:00:00-05:00"}
    ]
    provider.create_event.return_value = {"id": "evt_new", "summary": "Standup"}
    provider.update_event.return_value = {"id": "evt_1", "summary": "Updated"}
    provider.delete_event.return_value = {"status": "deleted", "event_id": "evt_1"}
    return provider


@pytest_asyncio.fixture
async def cal_client(aiohttp_client, bot_data, calendar_provider):
    inner = await aiohttp_client(make_app(bot_data=bot_data, calendar_provider=calendar_provider))
    return CsrfClient(inner)


@pytest.mark.asyncio
async def test_list_events_returns_envelope(cal_client):
    resp = await cal_client.get("/api/events")
    assert resp.status == 200
    payload = await resp.json()
    assert payload["data"]["events"][0]["summary"] == "Dentist"
    assert payload["data"]["days"] == 14


@pytest.mark.asyncio
async def test_list_events_respects_days(cal_client, calendar_provider):
    await cal_client.get("/api/events?days=7")
    args = calendar_provider.list_events.call_args.args[0]
    # 7-day window — end - start should be 7 days
    from datetime import date

    start = date.fromisoformat(args["start_date"])
    end = date.fromisoformat(args["end_date"])
    assert (end - start).days == 7


@pytest.mark.asyncio
async def test_create_event_validates_required(cal_client):
    resp = await cal_client.post("/api/events", json={"summary": "only summary"})
    assert resp.status == 400
    payload = await resp.json()
    assert payload["error"]["code"] == "missing_field"


@pytest.mark.asyncio
async def test_create_event_happy_path(cal_client, calendar_provider):
    resp = await cal_client.post(
        "/api/events",
        json={
            "summary": "Standup",
            "start_datetime": "2026-05-24T09:00",
            "end_datetime": "2026-05-24T09:30",
        },
    )
    assert resp.status == 201
    payload = await resp.json()
    assert payload["data"]["id"] == "evt_new"


@pytest.mark.asyncio
async def test_update_event_requires_at_least_one_field(cal_client):
    resp = await cal_client.patch("/api/events/evt_1", json={})
    assert resp.status == 400
    payload = await resp.json()
    assert payload["error"]["code"] == "missing_field"


@pytest.mark.asyncio
async def test_delete_event(cal_client, calendar_provider):
    resp = await cal_client.delete("/api/events/evt_1")
    assert resp.status == 200
    calendar_provider.delete_event.assert_called_once_with({"event_id": "evt_1"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "call"),
    [
        ("get", "/api/events", "list_events"),
        ("post", "/api/events", "create_event"),
        ("patch", "/api/events/evt_1", "update_event"),
        ("delete", "/api/events/evt_1", "delete_event"),
    ],
)
async def test_provider_errors_are_redacted(cal_client, calendar_provider, method, path, call):
    getattr(calendar_provider, call).side_effect = RuntimeError("rejected: Bearer FAKEVALUE")
    event = {
        "summary": "x",
        "start_datetime": "2026-05-24T09:00",
        "end_datetime": "2026-05-24T10:00",
    }
    kwargs = {"json": event} if method in {"post", "patch"} else {}
    resp = await getattr(cal_client, method)(path, **kwargs)
    assert resp.status == 502
    message = (await resp.json())["error"]["message"]
    assert message == "rejected: Bearer [REDACTED]"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"location": ""},
        {"description": ""},
        {"summary": "New", "location": ""},
    ],
)
async def test_update_event_empty_string_clears_the_field(cal_client, calendar_provider, body):
    resp = await cal_client.patch("/api/events/evt_1", json=body)
    assert resp.status == 200
    calendar_provider.update_event.assert_called_once_with({"event_id": "evt_1", **body})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        {"colour": "red"},  # unknown
        {"location": None},  # neither "clear" nor "leave alone" is certain
        {"location": 5},
        {"start_datetime": ""},
        {"summary": "  "},
    ],
)
async def test_update_event_rejects_bad_fields_without_updating(cal_client, calendar_provider, bad):
    resp = await cal_client.patch("/api/events/evt_1", json={"description": "ok", **bad})
    assert resp.status == 400
    error = (await resp.json())["error"]
    assert error["code"] == "invalid_field"
    assert next(iter(bad)) in error["message"]
    calendar_provider.update_event.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(("count", "truncated"), [(80, False), (MAX_EVENTS, True)])
async def test_list_events_returns_all_or_says_truncated(
    cal_client, calendar_provider, count, truncated
):
    calendar_provider.list_events.side_effect = lambda args: [
        {"id": f"evt_{i}", "summary": "x"} for i in range(count)
    ][: args["max_results"]]
    data = (await (await cal_client.get("/api/events?days=90")).json())["data"]
    assert len(data["events"]) == count
    assert data["truncated"] is truncated


@pytest.mark.asyncio
async def test_recurring_event_is_refused_with_409(cal_client, calendar_provider):
    calendar_provider.update_event.side_effect = RecurringEventError("is a recurring series")
    calendar_provider.delete_event.side_effect = RecurringEventError("is a recurring series")
    for resp in (
        await cal_client.patch("/api/events/evt_1", json={"summary": "x"}),
        await cal_client.delete("/api/events/evt_1"),
    ):
        assert resp.status == 409
        assert (await resp.json())["error"]["code"] == "recurring_event"


@pytest.mark.asyncio
async def test_recurring_event_choices_reach_the_provider(cal_client, calendar_provider):
    await cal_client.patch("/api/events/evt_1", json={"summary": "x", "whole_series": True})
    calendar_provider.update_event.assert_called_once_with(
        {"event_id": "evt_1", "whole_series": True, "summary": "x"}
    )

    await cal_client.delete("/api/events/evt_1?occurrence_start=2026-11-18T00:00:00Z")
    await cal_client.delete("/api/events/evt_1?whole_series=true")
    assert [c.args[0] for c in calendar_provider.delete_event.call_args_list] == [
        {"event_id": "evt_1", "occurrence_start": "2026-11-18T00:00:00Z"},
        {"event_id": "evt_1", "whole_series": True},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["summary", "start_datetime", "end_datetime"])
async def test_create_event_rejects_null_fields(cal_client, calendar_provider, field):
    body = {
        "summary": "x",
        "start_datetime": "2026-05-24T09:00",
        "end_datetime": "2026-05-24T10:00",
        field: None,
    }
    resp = await cal_client.post("/api/events", json=body)
    assert resp.status == 400
    assert field in (await resp.json())["error"]["message"]
    calendar_provider.create_event.assert_not_called()


def _sdk_error(cls: type[chronary.APIStatusError], status: int) -> chronary.APIStatusError:
    request = httpx.Request("GET", "https://calendar.invalid/")
    return cls("refused upstream", response=httpx.Response(status, request=request))


FAILURES = [
    (lambda: _sdk_error(chronary.NotFoundError, 404), 404),
    (lambda: _sdk_error(chronary.BadRequestError, 400), 400),
    (lambda: _sdk_error(chronary.AuthenticationError, 401), 502),
    (lambda: ValueError("unreadable reply"), 502),
]
TIMES = {"start_datetime": "2027-05-25T09:00", "end_datetime": "2027-05-25T10:00"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("make_error", "status"), FAILURES)
async def test_failure_says_whose_fault_it_was(cal_client, calendar_provider, make_error, status):
    calendar_provider.update_event.side_effect = make_error()
    calendar_provider.delete_event.side_effect = make_error()
    resp = await cal_client.patch("/api/events/evt_1", json={"summary": "x"})
    assert resp.status == status
    codes = {400: "invalid_field", 404: "not_found", 502: "provider_error"}
    assert (await resp.json())["error"]["code"] == codes[status]
    assert (await cal_client.delete("/api/events/evt_1")).status == status


@pytest.mark.asyncio
async def test_create_in_a_missing_calendar_is_not_a_missing_event(cal_client, calendar_provider):
    calendar_provider.create_event.side_effect = _sdk_error(chronary.NotFoundError, 404)
    resp = await cal_client.post("/api/events", json={"summary": "x", **TIMES})
    assert resp.status == 502


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "times",
    [
        {"start_datetime": "tomorrow", "end_datetime": "2027-05-25"},
        {"start_datetime": "01/03/2027", "end_datetime": "01/04/2027"},
        {"start_datetime": "2027-05-25", "end_datetime": "2027-05-25T10:00"},
        {"start_datetime": "9999-12-31T23:59", "end_datetime": "9999-12-31T23:59"},
    ],
)
async def test_unusable_dates_are_refused_with_400(aiohttp_client, bot_data, times):
    sdk = MagicMock()
    provider = ChronaryProvider(client=sdk, agent_id="a", calendar_id="c", timezone="Etc/GMT+5")
    client = CsrfClient(
        await aiohttp_client(make_app(bot_data=bot_data, calendar_provider=provider))
    )
    resp = await client.post("/api/events", json={"summary": "x", **times})
    assert resp.status == 400
    assert (await client.patch("/api/events/evt_1", json=times)).status == 400
    sdk.events.create.assert_not_called()
    sdk.events.update.assert_not_called()
