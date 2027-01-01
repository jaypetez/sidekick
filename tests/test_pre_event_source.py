"""PRE_EVENT_SOURCE switches pre-event reminders between polling and webhooks."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
import pytest_asyncio

from sidekick import reminders, runtime_config


def _setup(monkeypatch, source: str | None):
    monkeypatch.setenv("REMINDER_CHAT_ID", "-100123")
    monkeypatch.setenv("PRE_EVENT_REMINDER_MINUTES", "20")
    if source is None:
        monkeypatch.delenv("PRE_EVENT_SOURCE", raising=False)
    else:
        monkeypatch.setenv("PRE_EVENT_SOURCE", source)
    fake = MagicMock()
    with patch("sidekick.reminders.AsyncIOScheduler", return_value=fake):
        reminders.setup_scheduler(MagicMock(), MagicMock())
    return {c.kwargs["id"]: c.kwargs for c in fake.add_job.call_args_list}


def test_default_source_polls(monkeypatch):
    jobs = _setup(monkeypatch, None)
    assert "next_run_time" not in jobs["pre_event_check"]


def test_webhook_source_registers_check_paused(monkeypatch):
    jobs = _setup(monkeypatch, "webhook")
    assert jobs["pre_event_check"]["next_run_time"] is None
    assert "next_run_time" not in jobs["morning_summary"]


@pytest.mark.parametrize(("value", "ok"), [("poll", True), ("Webhook", True), ("push", False)])
def test_source_validation(value, ok):
    if ok:
        runtime_config.set_value("PRE_EVENT_SOURCE", value)
        assert runtime_config.pre_event_source() == value.lower()
    else:
        with pytest.raises(runtime_config.ConfigError):
            runtime_config.set_value("PRE_EVENT_SOURCE", value)


def test_garbage_env_value_falls_back_to_poll(monkeypatch):
    monkeypatch.setenv("PRE_EVENT_SOURCE", "carrier-pigeon")
    assert runtime_config.pre_event_source() == "poll"


@pytest.mark.asyncio
async def test_switching_source_live_pauses_and_resumes():
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from apscheduler.triggers.interval import IntervalTrigger

    scheduler = AsyncIOScheduler(timezone="UTC")
    scheduler.start(paused=True)
    try:
        scheduler.add_job(
            reminders.send_pre_event_reminders,
            IntervalTrigger(minutes=5),
            args=["bot", "mcp", "1", 30],
            id="pre_event_check",
        )
        runtime_config.set_value("PRE_EVENT_SOURCE", "webhook")
        reminders.apply_builtin_settings(scheduler)
        assert scheduler.get_job("pre_event_check").next_run_time is None

        runtime_config.set_value("PRE_EVENT_SOURCE", "poll")
        reminders.apply_builtin_settings(scheduler)
        assert scheduler.get_job("pre_event_check").next_run_time is not None
    finally:
        scheduler.shutdown(wait=False)


def test_webhook_secret_is_redacted_but_not_editable():
    assert "CHRONARY_WEBHOOK_SECRET" in runtime_config.SECRET_KEYS
    assert "CHRONARY_WEBHOOK_SECRET" not in runtime_config.EDITABLE_KEYS
    with pytest.raises(runtime_config.ConfigError):
        runtime_config.set_value("CHRONARY_WEBHOOK_SECRET", "whsec_x")


# --- pausing and resuming, whatever the source ------------------------------------


@pytest_asyncio.fixture
async def live_scheduler(monkeypatch):
    """A real scheduler (not running jobs) with the built-in jobs registered."""
    monkeypatch.setenv("REMINDER_CHAT_ID", "-100123")
    monkeypatch.setenv("PRE_EVENT_REMINDER_MINUTES", "20")
    monkeypatch.delenv("PRE_EVENT_SOURCE", raising=False)
    started = []

    def start(source: str):
        runtime_config.set_value("PRE_EVENT_SOURCE", source)
        scheduler = reminders.setup_scheduler(MagicMock(), MagicMock())
        scheduler.pause()
        started.append(scheduler)
        return scheduler

    yield start
    for scheduler in started:
        scheduler.shutdown(wait=False)


def _set_enabled(scheduler, enabled: bool):
    return reminders.update_reminder(scheduler, MagicMock(), "pre_event_check", enabled=enabled)


def _listed_as_paused(scheduler) -> bool:
    infos = {r["id"]: r for r in reminders.get_all_reminders(scheduler)}
    return infos["pre_event_check"]["paused"]


def _polling(scheduler) -> bool:
    return scheduler.get_job("pre_event_check").next_run_time is not None


@pytest.mark.asyncio
async def test_webhook_mode_pause_and_resume_never_start_polling(
    live_scheduler, tmp_reminders_file
):
    scheduler = live_scheduler("webhook")
    assert not _listed_as_paused(scheduler)  # alerts are on, though the job isn't

    assert _set_enabled(scheduler, False)["status"] == "paused"
    assert reminders.pre_event_paused()
    assert _listed_as_paused(scheduler)

    assert _set_enabled(scheduler, True)["status"] == "updated"
    assert not reminders.pre_event_paused()
    assert not _listed_as_paused(scheduler)
    assert not _polling(scheduler)


@pytest.mark.asyncio
async def test_poll_mode_pause_and_resume(live_scheduler, tmp_reminders_file):
    scheduler = live_scheduler("poll")
    _set_enabled(scheduler, False)
    assert _listed_as_paused(scheduler) and not _polling(scheduler)
    _set_enabled(scheduler, True)
    assert not _listed_as_paused(scheduler) and _polling(scheduler)


@pytest.mark.asyncio
async def test_pause_survives_switching_source(live_scheduler, tmp_reminders_file):
    scheduler = live_scheduler("webhook")
    _set_enabled(scheduler, False)
    runtime_config.set_value("PRE_EVENT_SOURCE", "poll")
    reminders.apply_builtin_settings(scheduler)
    assert _listed_as_paused(scheduler) and not _polling(scheduler)
    _set_enabled(scheduler, True)
    assert _polling(scheduler)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["poll", "webhook"])
async def test_resume_is_refused_while_lead_time_is_zero(
    live_scheduler, tmp_reminders_file, source
):
    scheduler = live_scheduler(source)
    runtime_config.set_value("PRE_EVENT_REMINDER_MINUTES", "0")
    reminders.apply_builtin_settings(scheduler)
    assert _listed_as_paused(scheduler)
    with pytest.raises(ValueError, match="PRE_EVENT_REMINDER_MINUTES is 0"):
        _set_enabled(scheduler, True)
    assert not _polling(scheduler)


@pytest.mark.asyncio
async def test_pausing_the_morning_summary_leaves_pre_event_alone(
    live_scheduler, tmp_reminders_file
):
    scheduler = live_scheduler("webhook")
    reminders.update_reminder(scheduler, MagicMock(), "morning_summary", enabled=False)
    assert not reminders.pre_event_paused()
