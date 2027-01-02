"""Tests for the built-in reminder functions: setup_scheduler, send_morning_summary,
send_pre_event_reminders, and the JSON event parsing helper.

These complement test_reminders.py (which focuses on custom-reminder CRUD)."""

import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from sidekick import reminders

# -------------------------------------------------------------------
# setup_scheduler
# -------------------------------------------------------------------


def test_setup_scheduler_no_reminder_chat_id_skips_jobs(monkeypatch):
    """Without REMINDER_CHAT_ID, no built-in jobs should be scheduled."""
    monkeypatch.delenv("REMINDER_CHAT_ID", raising=False)
    fake_scheduler = MagicMock()
    with patch("sidekick.reminders.AsyncIOScheduler", return_value=fake_scheduler) as scheduler_cls:
        result = reminders.setup_scheduler(MagicMock(), MagicMock())

    scheduler_cls.assert_called_once()
    fake_scheduler.add_job.assert_not_called()
    fake_scheduler.start.assert_called_once()
    assert result is fake_scheduler


def test_setup_scheduler_with_chat_id_schedules_both_jobs(monkeypatch):
    """With chat id set, morning_summary + pre_event_check should both register."""
    monkeypatch.setenv("REMINDER_CHAT_ID", "-100123")
    monkeypatch.setenv("MORNING_REMINDER_TIME", "08:15")
    monkeypatch.setenv("PRE_EVENT_REMINDER_MINUTES", "20")
    fake_scheduler = MagicMock()
    with patch("sidekick.reminders.AsyncIOScheduler", return_value=fake_scheduler):
        reminders.setup_scheduler(MagicMock(), MagicMock())

    job_ids = {call.kwargs["id"] for call in fake_scheduler.add_job.call_args_list}
    assert job_ids == {"morning_summary", "pre_event_check"}


def test_setup_scheduler_pre_event_minutes_zero_disables_check(monkeypatch):
    """PRE_EVENT_REMINDER_MINUTES=0 turns off the pre-event check job."""
    monkeypatch.setenv("REMINDER_CHAT_ID", "-100123")
    monkeypatch.setenv("PRE_EVENT_REMINDER_MINUTES", "0")
    fake_scheduler = MagicMock()
    with patch("sidekick.reminders.AsyncIOScheduler", return_value=fake_scheduler):
        reminders.setup_scheduler(MagicMock(), MagicMock())

    job_ids = {call.kwargs["id"] for call in fake_scheduler.add_job.call_args_list}
    assert job_ids == {"morning_summary"}


def test_setup_scheduler_skips_builtins_when_bot_is_none(monkeypatch):
    """Web-only mode: no Telegram Bot → built-in delivery jobs cannot run, so skip them."""
    monkeypatch.setenv("REMINDER_CHAT_ID", "-100123")  # would normally enable jobs
    monkeypatch.setenv("PRE_EVENT_REMINDER_MINUTES", "30")
    fake_scheduler = MagicMock()
    with patch("sidekick.reminders.AsyncIOScheduler", return_value=fake_scheduler):
        result = reminders.setup_scheduler(None, MagicMock())

    fake_scheduler.add_job.assert_not_called()
    fake_scheduler.start.assert_called_once()
    assert result is fake_scheduler


# -------------------------------------------------------------------
# _events_from_tool_result helper
# -------------------------------------------------------------------


def test_events_from_tool_result_empty_content():
    assert reminders._events_from_tool_result([]) == []


def test_events_from_tool_result_no_text_attr():
    assert reminders._events_from_tool_result([SimpleNamespace()]) == []


def test_events_from_tool_result_parses_json_list():
    block = SimpleNamespace(text='[{"id": "e1", "summary": "Dentist"}]')
    assert reminders._events_from_tool_result([block]) == [{"id": "e1", "summary": "Dentist"}]


def test_events_from_tool_result_rejects_non_list_payload():
    block = SimpleNamespace(text='{"id": "e1"}')
    with pytest.raises(ValueError, match="expected a list"):
        reminders._events_from_tool_result([block])


def test_events_from_tool_result_raises_on_error_payload():
    """MCP reports failures as ordinary text; that must not read as 'no events'."""
    block = SimpleNamespace(text='{"error": "Chronary 503"}')
    with pytest.raises(ValueError, match="Chronary 503"):
        reminders._events_from_tool_result([block])


# -------------------------------------------------------------------
# send_morning_summary
# -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_morning_summary_no_events_sends_brief():
    bot = MagicMock()
    bot.send_message = AsyncMock()
    session = MagicMock()
    session.call_tool = AsyncMock(
        return_value=SimpleNamespace(content=[SimpleNamespace(text="[]")])
    )
    await reminders.send_morning_summary(bot, session, "-100123")
    bot.send_message.assert_awaited_once()
    text = bot.send_message.await_args.kwargs["text"]
    assert "No events" in text


@pytest.mark.asyncio
async def test_send_morning_summary_with_events_lists_them():
    bot = MagicMock()
    bot.send_message = AsyncMock()
    session = MagicMock()
    payload = json.dumps(
        [
            {"summary": "Dentist", "start": "2026-05-23T09:00:00-05:00"},
            {"summary": "Lunch", "start": "2026-05-23T12:30:00-05:00"},
        ]
    )
    session.call_tool = AsyncMock(
        return_value=SimpleNamespace(content=[SimpleNamespace(text=payload)])
    )
    await reminders.send_morning_summary(bot, session, "-100123")
    text = bot.send_message.await_args.kwargs["text"]
    assert "Dentist" in text
    assert "Lunch" in text


@pytest.mark.asyncio
async def test_send_morning_summary_shows_local_time_for_utc_events(monkeypatch):
    """Regression: a 6:40 PM Pacific game arrived as 02:40 UTC and the summary
    said "2:40 AM". Times must be shown in the configured timezone."""

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 19, 7, 0, tzinfo=tz)

    monkeypatch.setattr(reminders, "datetime", FrozenDatetime)
    monkeypatch.setenv("TIMEZONE", "America/Los_Angeles")
    bot = MagicMock()
    bot.send_message = AsyncMock()
    session = MagicMock()
    payload = json.dumps(
        [
            {"summary": "Kraken game", "start": "2026-11-20T02:40:00Z"},
            {"summary": "Birthday", "start": "2026-11-19", "all_day": True},
            {"summary": "Conference", "start": "2026-11-17T17:00:00Z"},
        ]
    )
    session.call_tool = AsyncMock(
        return_value=SimpleNamespace(content=[SimpleNamespace(text=payload)])
    )
    await reminders.send_morning_summary(bot, session, "-100123")
    text = bot.send_message.await_args.kwargs["text"]
    assert "Kraken game — 6:40 PM" in text
    assert "2:40 AM" not in text
    assert "Birthday — all day" in text
    # Its start time would read as if it began today.
    assert "Conference — in progress since Tue Nov 17" in text


def test_format_time_converts_to_configured_timezone():
    assert reminders._format_time("2026-11-20T02:40:00Z", "America/Los_Angeles") == "6:40 PM"
    assert reminders._format_time("2026-11-19T18:40:00-08:00", "America/New_York") == "9:40 PM"
    assert reminders._format_time("2026-11-19", "America/Los_Angeles") == "2026-11-19"
    assert reminders._format_time("", "America/Los_Angeles") == "unknown time"


@pytest.mark.asyncio
async def test_send_morning_summary_swallows_mcp_failure():
    bot = MagicMock()
    bot.send_message = AsyncMock()
    session = MagicMock()
    session.call_tool = AsyncMock(side_effect=RuntimeError("mcp down"))
    await reminders.send_morning_summary(bot, session, "-100123")
    # Failure path: log + return; no message sent.
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_morning_summary_swallows_send_failure():
    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=RuntimeError("telegram down"))
    session = MagicMock()
    session.call_tool = AsyncMock(
        return_value=SimpleNamespace(content=[SimpleNamespace(text="[]")])
    )
    # Should not raise.
    await reminders.send_morning_summary(bot, session, "-100123")


# -------------------------------------------------------------------
# send_pre_event_reminders
# -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_pre_event_reminders_skips_all_day_events(monkeypatch):
    """Events without 'T' in their start are all-day; must not generate alerts."""
    monkeypatch.setattr(reminders, "_reminded_events", {})
    bot = MagicMock()
    bot.send_message = AsyncMock()
    session = MagicMock()
    payload = json.dumps([{"id": "e1", "summary": "Holiday", "start": "2026-05-23"}])
    session.call_tool = AsyncMock(
        return_value=SimpleNamespace(content=[SimpleNamespace(text=payload)])
    )
    await reminders.send_pre_event_reminders(bot, session, "-100123", 30)
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_pre_event_reminders_skips_provider_all_day_events(monkeypatch):
    """The provider emits all-day starts as midnight UTC plus an ``all_day`` flag."""
    from datetime import UTC, datetime, timedelta

    from sidekick.calendar.chronary import _event_to_dict

    monkeypatch.setattr(reminders, "_reminded_events", {})
    # Inside the 30-minute window, as UTC midnight is the evening before in Chicago.
    start = (datetime.now(UTC) + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    raw = {"id": "e1", "title": "Mom's birthday", "start_time": start, "end_time": start}
    all_day, timed = (
        _event_to_dict(raw | {"all_day": flag}, "America/Chicago") for flag in (True, False)
    )
    assert "T" in all_day["start"]
    bot = MagicMock()
    bot.send_message = AsyncMock()
    session = MagicMock()

    async def _check(event):
        session.call_tool = AsyncMock(
            return_value=SimpleNamespace(content=[SimpleNamespace(text=json.dumps([event]))])
        )
        await reminders.send_pre_event_reminders(bot, session, "-100123", 30)

    await _check(all_day)
    bot.send_message.assert_not_awaited()
    await _check(timed)  # same start, not all-day: still alerts
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_pre_event_reminders_survives_event_without_start(monkeypatch):
    """One event with a null start must not stop alerts for the others."""
    from datetime import UTC, datetime, timedelta

    monkeypatch.setattr(reminders, "_reminded_events", {})
    start = (datetime.now(UTC) + timedelta(minutes=20)).isoformat()
    payload = json.dumps(
        [{"id": "e1", "start": None}, {"id": "e2", "summary": "Dentist", "start": start}]
    )
    bot = MagicMock()
    bot.send_message = AsyncMock()
    session = MagicMock()
    session.call_tool = AsyncMock(
        return_value=SimpleNamespace(content=[SimpleNamespace(text=payload)])
    )
    await reminders.send_pre_event_reminders(bot, session, "-100123", 30)
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_pre_event_reminders_dedupes_same_event(monkeypatch):
    """Each event id should only trigger one alert."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    monkeypatch.setattr(reminders, "_reminded_events", {})
    tz = ZoneInfo("America/Chicago")
    # Schedule the event 10 minutes from "now".
    upcoming = (datetime.now(tz) + timedelta(minutes=10)).isoformat()

    bot = MagicMock()
    bot.send_message = AsyncMock()
    session = MagicMock()
    payload = json.dumps([{"id": "e42", "summary": "Standup", "start": upcoming}])
    session.call_tool = AsyncMock(
        return_value=SimpleNamespace(content=[SimpleNamespace(text=payload)])
    )

    await reminders.send_pre_event_reminders(bot, session, "-100123", 30)
    await reminders.send_pre_event_reminders(bot, session, "-100123", 30)

    # Sent exactly once despite two calls.
    assert bot.send_message.await_count == 1
    assert "Standup" in bot.send_message.await_args.kwargs["text"]


def _events_session(events):
    session = MagicMock()
    session.call_tool = AsyncMock(
        return_value=SimpleNamespace(content=[SimpleNamespace(text=json.dumps(events))])
    )
    return session


def _soon(minutes: int = 10) -> str:
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    return (datetime.now(ZoneInfo("America/Chicago")) + timedelta(minutes=minutes)).isoformat()


@pytest.mark.asyncio
async def test_failed_fetch_does_not_cause_duplicate_reminders(monkeypatch):
    """Regression: an MCP error payload used to read as [] and prune every
    already-reminded id, so the next good poll re-sent all of them."""
    monkeypatch.setattr(reminders, "_reminded_events", {})
    bot = MagicMock()
    bot.send_message = AsyncMock()
    event = {"id": "e1", "summary": "Standup", "start": _soon()}

    await reminders.send_pre_event_reminders(bot, _events_session([event]), "-1", 30)
    await reminders.send_pre_event_reminders(bot, _events_session({"error": "503"}), "-1", 30)
    await reminders.send_pre_event_reminders(bot, _events_session([event]), "-1", 30)

    assert bot.send_message.await_count == 1


@pytest.mark.asyncio
async def test_event_missing_from_truncated_list_is_not_re_reminded(monkeypatch):
    """Dropping out of a (50-capped) result set must not reset the dedupe."""
    monkeypatch.setattr(reminders, "_reminded_events", {})
    bot = MagicMock()
    bot.send_message = AsyncMock()
    event = {"id": "e1", "summary": "Standup", "start": _soon()}

    await reminders.send_pre_event_reminders(bot, _events_session([event]), "-1", 30)
    await reminders.send_pre_event_reminders(bot, _events_session([]), "-1", 30)
    await reminders.send_pre_event_reminders(bot, _events_session([event]), "-1", 30)

    assert bot.send_message.await_count == 1


@pytest.mark.asyncio
async def test_rescheduled_event_gets_a_new_reminder(monkeypatch):
    monkeypatch.setattr(reminders, "_reminded_events", {})
    bot = MagicMock()
    bot.send_message = AsyncMock()

    await reminders.send_pre_event_reminders(
        bot, _events_session([{"id": "e1", "summary": "A", "start": _soon(10)}]), "-1", 30
    )
    await reminders.send_pre_event_reminders(
        bot, _events_session([{"id": "e1", "summary": "A", "start": _soon(20)}]), "-1", 30
    )
    assert bot.send_message.await_count == 2


@pytest.mark.asyncio
async def test_past_events_are_pruned(monkeypatch):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    past = datetime.now(ZoneInfo("UTC")) - timedelta(hours=1)
    monkeypatch.setattr(reminders, "_reminded_events", {"old@x": past})
    bot = MagicMock()
    bot.send_message = AsyncMock()
    await reminders.send_pre_event_reminders(bot, _events_session([]), "-1", 30)
    assert reminders._reminded_events == {}


@pytest.mark.asyncio
async def test_markdown_title_is_escaped_and_delivered(monkeypatch):
    """A title with _ or * used to be rejected by Telegram (legacy Markdown),
    so the reminder was never sent and retried every 5 minutes."""
    monkeypatch.setattr(reminders, "_reminded_events", {})
    bot = MagicMock()
    bot.send_message = AsyncMock()
    event = {"id": "e1", "summary": "Q3_review *draft*", "start": _soon()}

    await reminders.send_pre_event_reminders(bot, _events_session([event]), "-1", 30)

    kwargs = bot.send_message.await_args.kwargs
    assert kwargs["parse_mode"] == "MarkdownV2"
    assert "Q3\\_review \\*draft\\*" in kwargs["text"]
    assert len(reminders._reminded_events) == 1


@pytest.mark.asyncio
async def test_pre_event_falls_back_to_plain_text(monkeypatch):
    from telegram.error import BadRequest

    monkeypatch.setattr(reminders, "_reminded_events", {})
    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=[BadRequest("can't parse entities"), None])
    event = {"id": "e1", "summary": "Weird [title", "start": _soon()}

    await reminders.send_pre_event_reminders(bot, _events_session([event]), "-1", 30)

    assert bot.send_message.await_count == 2
    assert "parse_mode" not in bot.send_message.await_args.kwargs
    assert "Weird [title" in bot.send_message.await_args.kwargs["text"]
    assert len(reminders._reminded_events) == 1


@pytest.mark.asyncio
async def test_untitled_event_does_not_crash(monkeypatch):
    monkeypatch.setattr(reminders, "_reminded_events", {})
    bot = MagicMock()
    bot.send_message = AsyncMock()
    await reminders.send_pre_event_reminders(
        bot, _events_session([{"id": "e1", "start": _soon()}]), "-1", 30
    )
    assert "untitled" in bot.send_message.await_args.kwargs["text"]


@pytest.mark.asyncio
async def test_hung_mcp_call_times_out(monkeypatch):
    import asyncio

    monkeypatch.setattr(reminders, "MCP_CALL_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(reminders, "_reminded_events", {})

    async def hang(*_a, **_k):
        await asyncio.sleep(10)

    session = MagicMock()
    session.call_tool = hang
    bot = MagicMock()
    bot.send_message = AsyncMock()
    await asyncio.wait_for(reminders.send_pre_event_reminders(bot, session, "-1", 30), 2)
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_pre_event_reminders_swallows_mcp_error(monkeypatch):
    monkeypatch.setattr(reminders, "_reminded_events", {})
    bot = MagicMock()
    bot.send_message = AsyncMock()
    session = MagicMock()
    session.call_tool = AsyncMock(side_effect=RuntimeError("mcp down"))
    await reminders.send_pre_event_reminders(bot, session, "-100123", 30)
    bot.send_message.assert_not_awaited()


# -------------------------------------------------------------------
# _format_time
# -------------------------------------------------------------------


def test_format_time_handles_iso():
    out = reminders._format_time("2026-05-23T09:00:00-05:00")
    assert "9:00" in out


def test_format_time_passthrough_for_all_day():
    assert reminders._format_time("2026-05-23") == "2026-05-23"


def test_format_time_empty():
    assert reminders._format_time("") == "unknown time"


def test_format_time_malformed_iso_returns_raw():
    assert reminders._format_time("not-a-date") == "not-a-date"


def _live_builtin_scheduler(pre_event_minutes: int = 30):
    """A real (paused) AsyncIOScheduler with both built-in jobs registered."""
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from apscheduler.triggers.cron import CronTrigger
    from apscheduler.triggers.interval import IntervalTrigger

    scheduler = AsyncIOScheduler(timezone="UTC")
    scheduler.start(paused=True)
    scheduler.add_job(
        reminders.send_morning_summary,
        CronTrigger(hour=7, minute=30, timezone="UTC"),
        args=["bot", "mcp", "123"],
        id="morning_summary",
    )
    if pre_event_minutes:
        scheduler.add_job(
            reminders.send_pre_event_reminders,
            IntervalTrigger(minutes=5),
            args=["bot", "mcp", "123", pre_event_minutes],
            id="pre_event_check",
        )
    return scheduler


@pytest.mark.asyncio
async def test_apply_builtin_settings_reschedules_morning_and_lead_time():
    from sidekick import runtime_config

    scheduler = _live_builtin_scheduler()
    try:
        runtime_config.set_value("MORNING_REMINDER_TIME", "06:15")
        runtime_config.set_value("PRE_EVENT_REMINDER_MINUTES", "45")
        assert reminders.apply_builtin_settings(scheduler) == []

        trigger = scheduler.get_job("morning_summary").trigger
        fields = {f.name: str(f) for f in trigger.fields}
        assert (fields["hour"], fields["minute"]) == ("6", "15")
        assert scheduler.get_job("pre_event_check").args[3] == 45
    finally:
        scheduler.shutdown(wait=False)


@pytest.mark.asyncio
async def test_apply_builtin_settings_zero_minutes_pauses_then_resumes():
    from sidekick import runtime_config

    scheduler = _live_builtin_scheduler()
    try:
        runtime_config.set_value("PRE_EVENT_REMINDER_MINUTES", "0")
        reminders.apply_builtin_settings(scheduler)
        assert scheduler.get_job("pre_event_check").next_run_time is None

        runtime_config.set_value("PRE_EVENT_REMINDER_MINUTES", "20")
        reminders.apply_builtin_settings(scheduler)
        job = scheduler.get_job("pre_event_check")
        assert job.next_run_time is not None
        assert job.args[3] == 20
    finally:
        scheduler.shutdown(wait=False)


@pytest.mark.asyncio
async def test_apply_builtin_settings_reports_unregistered_job():
    """If the check was off at startup there's no job to edit — needs a restart."""
    from sidekick import runtime_config

    scheduler = _live_builtin_scheduler(pre_event_minutes=0)
    try:
        runtime_config.set_value("PRE_EVENT_REMINDER_MINUTES", "15")
        assert reminders.apply_builtin_settings(scheduler) == ["PRE_EVENT_REMINDER_MINUTES"]
    finally:
        scheduler.shutdown(wait=False)


# -------------------------------------------------------------------
# User changes to built-ins: saved, and not undone by other changes
# -------------------------------------------------------------------


@pytest_asyncio.fixture
async def start_bot(monkeypatch):
    """Start a real scheduler as the bot does; call again to simulate a restart."""
    from sidekick import runtime_config

    monkeypatch.setenv("REMINDER_CHAT_ID", "-100123")
    monkeypatch.setenv("MORNING_REMINDER_TIME", "07:30")
    monkeypatch.setenv("PRE_EVENT_REMINDER_MINUTES", "30")
    monkeypatch.delenv("PRE_EVENT_SOURCE", raising=False)
    running = []

    def _start():
        if running:
            running.pop().shutdown(wait=False)
        runtime_config.reset_cache()  # only what's on disk survives
        running.append(reminders.setup_scheduler(MagicMock(), MagicMock()))
        return running[0]

    yield _start
    for scheduler in running:
        scheduler.shutdown(wait=False)


def _morning(scheduler) -> tuple[str, str]:
    fields = {f.name: str(f) for f in scheduler.get_job("morning_summary").trigger.fields}
    return fields["hour"], fields["minute"]


def _is_paused(scheduler, job_id: str) -> bool:
    return scheduler.get_job(job_id).next_run_time is None


def _update(scheduler, reminder_id: str, **changes):
    return reminders.update_reminder(scheduler, MagicMock(), reminder_id, **changes)


@pytest.mark.asyncio
async def test_builtin_changes_survive_restart(start_bot):
    scheduler = start_bot()
    _update(scheduler, "morning_summary", hour=6, minute=0)
    assert _update(scheduler, "pre_event_check", enabled=False)["status"] == "paused"

    scheduler = start_bot()
    assert _morning(scheduler) == ("6", "0")
    assert not _is_paused(scheduler, "morning_summary")
    assert _is_paused(scheduler, "pre_event_check")

    _update(scheduler, "pre_event_check", enabled=True)
    assert not _is_paused(scheduler, "pre_event_check")
    assert not _is_paused(start_bot(), "pre_event_check")


@pytest.mark.asyncio
async def test_saving_one_setting_leaves_other_builtins_alone(start_bot):
    from sidekick.services import settings as settings_service

    scheduler = start_bot()
    _update(scheduler, "morning_summary", hour=6, minute=0, enabled=False)

    # As a client that submits the whole form does: only the lead time differs.
    await settings_service.update(
        {
            "MORNING_REMINDER_TIME": "06:00",
            "PRE_EVENT_REMINDER_MINUTES": "45",
            "PRE_EVENT_SOURCE": "poll",
        },
        scheduler=scheduler,
    )

    assert _morning(scheduler) == ("6", "0")
    assert _is_paused(scheduler, "morning_summary")
    assert scheduler.get_job("pre_event_check").args[3] == 45


@pytest.mark.asyncio
async def test_changing_time_of_paused_summary_keeps_it_paused(start_bot):
    from sidekick.services import settings as settings_service

    scheduler = start_bot()
    _update(scheduler, "morning_summary", enabled=False)

    _update(scheduler, "morning_summary", hour=6)
    assert _morning(scheduler) == ("6", "30")
    assert _is_paused(scheduler, "morning_summary")

    await settings_service.update({"MORNING_REMINDER_TIME": "05:15"}, scheduler=scheduler)
    assert _morning(scheduler) == ("5", "15")
    assert _is_paused(scheduler, "morning_summary")

    _update(scheduler, "morning_summary", enabled=True)
    assert scheduler.get_job("morning_summary").next_run_time.strftime("%H:%M") == "05:15"


@pytest.mark.asyncio
async def test_user_pause_is_separate_from_webhook_mode(start_bot):
    from sidekick.services import settings as settings_service

    scheduler = start_bot()

    async def switch(source):
        await settings_service.update({"PRE_EVENT_SOURCE": source}, scheduler=scheduler)

    # Idle because of webhook mode only: polling comes back with the source.
    await switch("webhook")
    await switch("poll")
    assert not _is_paused(scheduler, "pre_event_check")

    # Paused by the user: switching back and forth, or a new lead time, doesn't resume it.
    _update(scheduler, "pre_event_check", enabled=False)
    await switch("webhook")
    await switch("poll")
    await settings_service.update({"PRE_EVENT_REMINDER_MINUTES": "10"}, scheduler=scheduler)
    assert _is_paused(scheduler, "pre_event_check")

    _update(scheduler, "pre_event_check", enabled=True)
    assert not _is_paused(scheduler, "pre_event_check")
    assert scheduler.get_job("pre_event_check").args[3] == 10


@pytest.mark.asyncio
async def test_resuming_check_with_zero_lead_time_is_an_error(start_bot):
    from sidekick.services import settings as settings_service

    scheduler = start_bot()
    await settings_service.update({"PRE_EVENT_REMINDER_MINUTES": "0"}, scheduler=scheduler)
    with pytest.raises(ValueError, match="PRE_EVENT_REMINDER_MINUTES is 0"):
        _update(scheduler, "pre_event_check", enabled=True)
    assert _is_paused(scheduler, "pre_event_check")


@pytest.mark.asyncio
async def test_failed_save_changes_nothing(start_bot, monkeypatch):
    from sidekick import runtime_config

    scheduler = start_bot()

    def disk_full(_overlay):
        raise OSError("disk full")

    with monkeypatch.context() as broken:
        broken.setattr(runtime_config, "_persist", disk_full)
        with pytest.raises(OSError):
            _update(scheduler, "pre_event_check", enabled=False)
        with pytest.raises(OSError):
            _update(scheduler, "morning_summary", hour=9, minute=0)
    assert not runtime_config.builtin_paused("pre_event_check")
    assert not _is_paused(scheduler, "pre_event_check")
    assert runtime_config.get("MORNING_REMINDER_TIME") == "07:30"

    # The failed time edit must not come back with the next change either.
    _update(scheduler, "morning_summary", enabled=True)
    assert _morning(scheduler) == ("7", "30")


@pytest.mark.asyncio
async def test_half_failed_change_leaves_job_matching_saved_state(start_bot, monkeypatch):
    from sidekick import runtime_config

    scheduler = start_bot()
    monkeypatch.setattr(runtime_config, "set_builtin_paused", MagicMock(side_effect=OSError))
    with pytest.raises(OSError):
        _update(scheduler, "morning_summary", hour=6, minute=0, enabled=False)
    assert runtime_config.get("MORNING_REMINDER_TIME") == "06:00"
    assert _morning(scheduler) == ("6", "0")
    assert not _is_paused(scheduler, "morning_summary")


@pytest.mark.asyncio
async def test_retrying_a_failed_settings_save_updates_the_job(start_bot, monkeypatch):
    """Regression: the retry saw an unchanged value and left the job at the old time."""
    from sidekick import runtime_config
    from sidekick.services import settings as settings_service

    scheduler = start_bot()
    changes = {"MORNING_REMINDER_TIME": "06:00", "PRE_EVENT_REMINDER_MINUTES": "45"}

    def disk_full(_overlay):
        raise OSError("disk full")

    with monkeypatch.context() as broken:
        broken.setattr(runtime_config, "_persist", disk_full)
        with pytest.raises(OSError):
            await settings_service.update(changes, scheduler=scheduler)

    await settings_service.update(changes, scheduler=scheduler)
    assert _morning(scheduler) == ("6", "0")
    assert scheduler.get_job("pre_event_check").args[3] == 45


def test_paused_state_is_not_exposed_as_a_setting():
    from sidekick import runtime_config

    runtime_config.set_builtin_paused("morning_summary", True)
    assert runtime_config.builtin_paused("morning_summary")
    assert set(runtime_config.as_dict(redacted=True)) == runtime_config.EDITABLE_KEYS


@pytest.mark.asyncio
@pytest.mark.parametrize("bot", [None, MagicMock()], ids=["web-only", "no-chat-id"])
async def test_saving_morning_time_needs_no_restart_when_builtins_are_inactive(monkeypatch, bot):
    """A restart can't register the built-in jobs in these modes, so don't ask for one."""
    from sidekick.services import settings as settings_service

    monkeypatch.delenv("REMINDER_CHAT_ID", raising=False)
    monkeypatch.delenv("PRE_EVENT_REMINDER_MINUTES", raising=False)
    scheduler = reminders.setup_scheduler(bot, MagicMock())
    try:
        result = await settings_service.update(
            {"MORNING_REMINDER_TIME": "06:45"}, scheduler=scheduler
        )
        assert result["restart_required"] == []
    finally:
        scheduler.shutdown(wait=False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("now", "start", "lead"),
    [
        ("2027-03-01T23:40", "2027-03-02T00:00", 30),
        ("2027-03-01T09:10", "2027-03-02T09:00", 1440),
        ("2027-03-01T09:10", "2027-03-01T09:30", 10**12),
    ],
    ids=["just after midnight", "a day ahead", "longer than a list may be"],
)
async def test_pre_event_check_looks_as_far_ahead_as_the_lead_time(monkeypatch, now, start, lead):
    from sidekick.calendar.chronary import MAX_LIST_DAYS

    event = {"id": "e1", "summary": "Late train", "start": f"{start}:00-06:00"}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(now).replace(tzinfo=tz)

    async def call_tool(_name, args):
        first, last = (datetime.fromisoformat(args[k]).date() for k in ("start_date", "end_date"))
        assert (last - first).days < MAX_LIST_DAYS
        found = first <= datetime.fromisoformat(start).date() <= last
        return MagicMock(content=[MagicMock(text=json.dumps([event] if found else []))])

    monkeypatch.setattr(reminders, "datetime", Clock)
    reminders._reminded_events.clear()
    bot = MagicMock(send_message=AsyncMock())

    await reminders.send_pre_event_reminders(bot, MagicMock(call_tool=call_tool), "1", lead)

    bot.send_message.assert_awaited_once()
