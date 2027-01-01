"""ChronaryProvider.find_free_time: "when am I free Thursday afternoon?".

Uses a MagicMock chronary client; ``client.availability.get_calendar`` returns
15-minute free slots in UTC, the way Chronary does.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import httpx
import pytest

from sidekick.calendar.chronary import MAX_FREE_WINDOWS, ChronaryProvider

TZ = "America/Chicago"  # UTC-6 in December
LONG_AGO = datetime(2000, 1, 1, tzinfo=ZoneInfo(TZ))


def _provider(slots: list[tuple[str, str]]) -> tuple[ChronaryProvider, MagicMock]:
    client = MagicMock()
    client.availability.get_calendar.return_value = SimpleNamespace(
        calendar_id="cal_test",
        slots=[SimpleNamespace(start=s, end=e) for s, e in slots],
        availability_state="complete",
        warnings=[],
    )
    provider = ChronaryProvider(
        client=client, agent_id="agt_test", calendar_id="cal_test", timezone=TZ
    )
    return provider, client


def _quarter_hours(start_utc: str, end_utc: str) -> list[tuple[str, str]]:
    """Chronary-style 15-minute slots covering [start, end)."""
    t = datetime.fromisoformat(start_utc)
    end = datetime.fromisoformat(end_utc)
    out = []
    while t < end:
        out.append((t.isoformat(), (t + timedelta(minutes=15)).isoformat()))
        t += timedelta(minutes=15)
    return out


@pytest.fixture(autouse=True)
def frozen_now():
    with patch("sidekick.calendar.chronary._now", return_value=LONG_AGO):
        yield


def test_queries_whole_local_days_in_utc_at_finest_slot_size():
    provider, client = _provider([])

    provider.find_free_time({"start_date": "2030-12-12", "end_date": "2030-12-13"})

    client.availability.get_calendar.assert_called_once_with(
        "cal_test",
        start="2030-12-12T06:00:00Z",
        end="2030-12-14T06:00:00Z",
        duration="15m",
    )


def _all_day_client(tz, *, timed=(), rules=None, sources=None):
    """Chronary with an all-day event on Wednesday 2030-12-11, queried for Tue-Thu.

    Free slots follow its docs: the event is busy for the whole UTC day.
    """
    from chronary import NotFoundError

    provider, client = _provider([])
    provider.timezone = tz
    events = [("2030-12-11T00:00:00+00:00", "2030-12-12T00:00:00+00:00", True)]
    events += [(s, e, False) for s, e in timed]

    def busy(t):
        return any(datetime.fromisoformat(s) <= t < datetime.fromisoformat(e) for s, e, _ in events)

    def availability(_calendar, *, start, end, duration):
        slots = _quarter_hours(start, end)
        return SimpleNamespace(
            slots=[
                SimpleNamespace(start=s, end=e)
                for s, e in slots
                if not busy(datetime.fromisoformat(s))
            ],
            availability_state="complete",
            warnings=[],
            sources=sources,
        )

    client.availability.get_calendar.side_effect = availability
    client.events.list.return_value = [
        SimpleNamespace(start_time=s, end_time=e, all_day=a, status="confirmed")
        for s, e, a in events
    ]
    if rules is None:
        client.calendars.get_availability_rules.side_effect = NotFoundError(
            "no rules", response=httpx.Response(404, request=httpx.Request("GET", "http://x"))
        )
    else:
        client.calendars.get_availability_rules.return_value = rules
    return provider


TUE_TO_THU = {"start_date": "2030-12-10", "end_date": "2030-12-12", "duration_minutes": 30}


def _hours(result):
    return [(w["start"][:16], w["end"][11:16]) for w in result["free"]]


@pytest.mark.parametrize("tz", ["America/Los_Angeles", "Asia/Tokyo", "UTC"])
def test_all_day_event_blocks_the_local_day(tz):
    result = _all_day_client(tz).find_free_time(TUE_TO_THU)
    assert _hours(result) == [("2030-12-10T08:00", "20:00"), ("2030-12-12T08:00", "20:00")]


def test_time_given_back_next_to_an_all_day_event_leaves_out_other_events():
    # Tuesday 17:00-18:00 in Los Angeles, inside the UTC day of the event.
    provider = _all_day_client(
        "America/Los_Angeles", timed=[("2030-12-11T01:00:00+00:00", "2030-12-11T02:00:00+00:00")]
    )
    assert _hours(provider.find_free_time(TUE_TO_THU)) == [
        ("2030-12-10T08:00", "17:00"),
        ("2030-12-10T18:00", "20:00"),
        ("2030-12-12T08:00", "20:00"),
    ]


def test_availability_rules_keep_hidden_time_hidden():
    """Buffers and working hours can't be worked out from events; stay on the safe side."""
    rules = SimpleNamespace(buffer_before_minutes=15, buffer_after_minutes=0, working_hours=None)
    provider = _all_day_client("America/Los_Angeles", rules=rules)
    assert _hours(provider.find_free_time(TUE_TO_THU)) == [
        ("2030-12-10T08:00", "16:00"),
        ("2030-12-12T08:00", "20:00"),
    ]


def test_external_calendar_keeps_hidden_time_hidden():
    """Its events may not be in Sidekick's list, so the time may really be busy."""
    sources = SimpleNamespace(external="current", last_synced_at="2030-12-10T00:00:00Z")
    provider = _all_day_client("America/Los_Angeles", sources=sources)
    assert _hours(provider.find_free_time(TUE_TO_THU))[0] == ("2030-12-10T08:00", "16:00")


def test_cancelled_all_day_event_blocks_nothing():
    provider, client = _provider(
        _quarter_hours("2030-12-12T14:00:00+00:00", "2030-12-13T02:00:00+00:00")
    )
    client.events.list.return_value = [
        SimpleNamespace(
            start_time="2030-12-12T00:00:00+00:00",
            end_time="2030-12-13T00:00:00+00:00",
            all_day=True,
            status="cancelled",
        )
    ]
    result = provider.find_free_time({"start_date": "2030-12-12"})
    assert _hours(result) == [("2030-12-12T08:00", "20:00")]


def test_adjacent_slots_merge_into_one_window_in_local_time():
    # 18:00-21:00 UTC = 12:00-15:00 Chicago
    provider, _ = _provider(
        _quarter_hours("2030-12-12T18:00:00+00:00", "2030-12-12T21:00:00+00:00")
    )

    result = provider.find_free_time({"start_date": "2030-12-12", "duration_minutes": 60})

    assert result["free"] == [
        {"start": "2030-12-12T12:00-06:00", "end": "2030-12-12T15:00-06:00", "minutes": 180}
    ]
    assert result["timezone"] == TZ
    assert result["truncated"] is False


def test_windows_shorter_than_duration_are_dropped():
    slots = _quarter_hours("2030-12-12T15:00:00+00:00", "2030-12-12T15:30:00+00:00")  # 30 min
    slots += _quarter_hours("2030-12-12T17:00:00+00:00", "2030-12-12T19:00:00+00:00")  # 2 h
    provider, _ = _provider(slots)

    result = provider.find_free_time({"start_date": "2030-12-12", "duration_minutes": 45})

    assert [w["minutes"] for w in result["free"]] == [120]


def test_free_all_day_is_clipped_to_requested_hours_per_day():
    # Two whole free days (local midnight to midnight).
    provider, _ = _provider([("2030-12-12T06:00:00Z", "2030-12-14T06:00:00Z")])

    result = provider.find_free_time(
        {
            "start_date": "2030-12-12",
            "end_date": "2030-12-13",
            "earliest_hour": 12,
            "latest_hour": 17,
        }
    )

    assert [(w["start"], w["end"]) for w in result["free"]] == [
        ("2030-12-12T12:00-06:00", "2030-12-12T17:00-06:00"),
        ("2030-12-13T12:00-06:00", "2030-12-13T17:00-06:00"),
    ]
    assert result["hours"] == "12:00-17:00"


def test_default_hours_are_waking_hours():
    provider, _ = _provider([("2030-12-12T06:00:00Z", "2030-12-13T06:00:00Z")])

    result = provider.find_free_time({"start_date": "2030-12-12"})

    assert [(w["start"], w["end"]) for w in result["free"]] == [
        ("2030-12-12T08:00-06:00", "2030-12-12T20:00-06:00")
    ]


def test_time_already_past_today_is_not_offered():
    provider, _ = _provider([("2030-12-12T06:00:00Z", "2030-12-13T06:00:00Z")])
    now = datetime(2030, 12, 12, 14, 30, tzinfo=ZoneInfo(TZ))

    with patch("sidekick.calendar.chronary._now", return_value=now):
        result = provider.find_free_time({"start_date": "2030-12-12"})

    assert result["free"][0]["start"] == "2030-12-12T14:30-06:00"


def test_results_are_capped():
    # Many short, separate windows on one day: more than the cap.
    slots = []
    t = datetime(2030, 12, 12, 14, 0, tzinfo=ZoneInfo("UTC"))  # 08:00 local
    for _ in range(MAX_FREE_WINDOWS + 5):
        slots.append((t.isoformat(), (t + timedelta(minutes=5)).isoformat()))
        t += timedelta(minutes=10)
    provider, _ = _provider(slots)

    result = provider.find_free_time({"start_date": "2030-12-12", "duration_minutes": 5})

    assert len(result["free"]) == MAX_FREE_WINDOWS
    assert result["truncated"] is True


@pytest.mark.parametrize(
    ("args", "match"),
    [
        ({"start_date": "2030-12-12", "end_date": "2030-12-11"}, "before"),
        ({"start_date": "2030-12-01", "end_date": "2030-12-20"}, "14 days"),
        ({"start_date": "2030-12-12", "duration_minutes": -5}, "positive"),
        ({"start_date": "2030-12-12", "earliest_hour": 18, "latest_hour": 9}, "after"),
        ({"start_date": "2030-12-12", "latest_hour": 30}, "0-24"),
    ],
)
def test_invalid_arguments_raise(args, match):
    provider, client = _provider([])
    with pytest.raises(ValueError, match=match):
        provider.find_free_time(args)
    client.availability.get_calendar.assert_not_called()


def test_datetime_slot_values_are_accepted():
    """The SDK may hand back datetimes rather than strings."""
    utc = ZoneInfo("UTC")
    provider, _ = _provider(
        [(datetime(2030, 12, 12, 18, tzinfo=utc), datetime(2030, 12, 12, 19, tzinfo=utc))]
    )

    result = provider.find_free_time({"start_date": "2030-12-12"})

    assert result["free"][0]["start"] == "2030-12-12T12:00-06:00"


def test_complete_availability_adds_no_warning():
    provider, _ = _provider([])
    result = provider.find_free_time({"start_date": "2030-12-12"})
    assert "availability_state" not in result


def test_incomplete_availability_is_passed_on():
    provider, client = _provider([("2030-12-12T18:00:00Z", "2030-12-12T19:00:00Z")])
    response = client.availability.get_calendar.return_value
    response.availability_state = "stale"
    response.warnings = [SimpleNamespace(code="availability_incomplete", message="iCal feed stale")]

    result = provider.find_free_time({"start_date": "2030-12-12"})

    assert result["availability_state"] == "stale"
    assert result["warnings"] == ["iCal feed stale"]
    assert result["free"]  # windows are still returned


def test_fourteen_days_counting_both_ends_is_the_limit():
    provider, _ = _provider([])
    provider.find_free_time({"start_date": "2030-11-01", "end_date": "2030-11-14"})
    with pytest.raises(ValueError, match="14 days"):
        provider.find_free_time({"start_date": "2030-11-01", "end_date": "2030-11-15"})


@pytest.mark.parametrize(
    ("day", "slots", "window"),
    [
        # Clocks jump from 2:00 to 3:00: 1:00-3:00 is one hour.
        (
            "2026-03-08",
            ("2026-03-08T06:00:00Z", "2026-03-09T05:00:00Z"),
            {"start": "2026-03-08T01:00-06:00", "end": "2026-03-08T03:00-05:00", "minutes": 60},
        ),
        # Clocks go back from 2:00 to 1:00: 1:00-3:00 is three hours.
        (
            "2026-11-01",
            ("2026-11-01T05:00:00Z", "2026-11-02T06:00:00Z"),
            {"start": "2026-11-01T01:00-05:00", "end": "2026-11-01T03:00-06:00", "minutes": 180},
        ),
    ],
)
def test_window_length_is_elapsed_time_across_dst(day, slots, window):
    provider, _ = _provider([slots])
    args = {"start_date": day, "earliest_hour": 1, "latest_hour": 3}

    assert provider.find_free_time(args)["free"] == [window]
    too_long = provider.find_free_time({**args, "duration_minutes": window["minutes"] + 1})
    assert too_long["free"] == []
