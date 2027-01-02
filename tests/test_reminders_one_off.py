"""One-off ("date") reminders: "remind me in 2 hours", "remind me Friday at 3pm".

They fire once at ``run_at``, then remove themselves from reminders.json.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import anthropic
import pytest
from apscheduler.events import EVENT_JOB_EXECUTED, EVENT_JOB_MISSED
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.date import DateTrigger

from sidekick import reminders
from sidekick.agent import REMINDER_TOOL_DEFS, SidekickAgent

TZ = "America/Chicago"  # tests/conftest.py sets TIMEZONE to this


@pytest.fixture
def scheduler():
    sched = BackgroundScheduler(timezone="UTC")
    sched.start(paused=True)
    yield sched
    sched.shutdown(wait=False)


def _saved(path: str) -> list[dict]:
    return json.loads(Path(path).read_text())


def _local(delta: timedelta) -> datetime:
    return datetime.now(ZoneInfo(TZ)) + delta


# --- trigger building --------------------------------------------------------


def test_naive_run_at_is_read_in_configured_timezone():
    trigger = reminders._build_trigger({"type": "date", "run_at": "2999-01-02T15:30"}, TZ)
    assert isinstance(trigger, DateTrigger)
    assert trigger.run_date == datetime(2999, 1, 2, 15, 30, tzinfo=ZoneInfo(TZ))


def test_offset_run_at_is_kept():
    trigger = reminders._build_trigger({"type": "date", "run_at": "2999-01-02T15:30+00:00"}, TZ)
    assert isinstance(trigger, DateTrigger)
    assert trigger.run_date.utcoffset() == timedelta(0)


@pytest.mark.parametrize("run_at", ["", "next friday", None, 42])
def test_invalid_run_at_is_rejected(run_at):
    with pytest.raises(ValueError, match="run_at"):
        reminders._build_trigger({"type": "date", "run_at": run_at}, TZ)


def test_past_run_at_is_rejected_unless_allowed():
    past = {"type": "date", "run_at": _local(-timedelta(minutes=1)).isoformat()}
    with pytest.raises(ValueError, match="in the past"):
        reminders._build_trigger(past, TZ)
    assert isinstance(reminders._build_trigger(past, TZ, allow_past=True), DateTrigger)


# --- add / update ------------------------------------------------------------


def test_add_one_off_persists_resolved_time_and_schedules_job(tmp_reminders_file, scheduler):
    when = _local(timedelta(hours=2)).replace(second=0, microsecond=0, tzinfo=None)

    r = reminders.add_reminder(
        scheduler, MagicMock(), "move the laundry", None, None, run_at=when.isoformat()
    )

    # Stored with its offset so a later TIMEZONE change can't move it.
    stored = r["schedule"]
    assert stored["type"] == "date"
    assert datetime.fromisoformat(stored["run_at"]) == when.replace(tzinfo=ZoneInfo(TZ))
    assert _saved(tmp_reminders_file) == [r]
    job = scheduler.get_job(r["id"])
    assert isinstance(job.trigger, DateTrigger)
    assert job.kwargs == {"reminder_id": r["id"], "run_at": stored["run_at"]}


def test_add_past_one_off_saves_nothing(tmp_reminders_file, scheduler):
    with pytest.raises(ValueError, match="in the past"):
        reminders.add_reminder(
            scheduler, MagicMock(), "too late", None, None, run_at="2000-01-01T09:00"
        )
    assert not Path(tmp_reminders_file).exists()
    assert scheduler.get_jobs() == []


def test_recurring_jobs_get_no_reminder_id(tmp_reminders_file, scheduler):
    r = reminders.add_reminder(scheduler, MagicMock(), "daily", 9, 0)
    assert scheduler.get_job(r["id"]).kwargs == {}


def test_update_one_off_rejects_hour_minute(tmp_reminders_file, scheduler):
    r = reminders.add_reminder(
        scheduler, MagicMock(), "x", None, None, run_at=_local(timedelta(hours=1)).isoformat()
    )
    with pytest.raises(ValueError, match="run_at"):
        reminders.update_reminder(scheduler, MagicMock(), r["id"], hour=10)


def test_update_run_at_reschedules(tmp_reminders_file, scheduler):
    r = reminders.add_reminder(scheduler, MagicMock(), "x", 9, 0)
    later = _local(timedelta(days=1)).replace(microsecond=0)

    reminders.update_reminder(scheduler, MagicMock(), r["id"], run_at=later.isoformat())

    assert _saved(tmp_reminders_file)[0]["schedule"] == {
        "type": "date",
        "run_at": later.isoformat(),
    }
    assert isinstance(scheduler.get_job(r["id"]).trigger, DateTrigger)


def test_builtin_cannot_become_one_off(scheduler):
    with pytest.raises(ValueError):
        reminders.update_reminder(
            scheduler, MagicMock(), "morning_summary", run_at="2999-01-01T09:00"
        )


def test_listing_shows_one_off_type(tmp_reminders_file, scheduler):
    reminders.add_reminder(
        scheduler, MagicMock(), "x", None, None, run_at=_local(timedelta(hours=1)).isoformat()
    )
    assert [r["type"] for r in reminders.get_all_reminders(scheduler)] == ["once"]


# --- firing ------------------------------------------------------------------


def _agent() -> MagicMock:
    agent = MagicMock()
    agent.process_message = AsyncMock(return_value="Time to move the laundry.")
    agent.bot = MagicMock()
    agent.bot.send_message = AsyncMock()
    return agent


@pytest.mark.asyncio
async def test_fired_one_off_removes_itself(tmp_reminders_file, monkeypatch):
    monkeypatch.setenv("REMINDER_CHAT_ID", "123")
    reminders._write_reminders_file(
        [
            {"id": "once", "message": "a", "schedule": {"type": "date", "run_at": "2999-01-01"}},
            {"id": "keep", "message": "b", "schedule": {"type": "cron", "hour": 9, "minute": 0}},
        ]
    )
    agent = _agent()

    await reminders.send_custom_reminder(agent, "a", reminder_id="once", run_at="2999-01-01")

    agent.bot.send_message.assert_awaited_once()
    assert [r["id"] for r in _saved(tmp_reminders_file)] == ["keep"]


@pytest.mark.asyncio
async def test_fired_one_off_is_removed_even_when_undeliverable(tmp_reminders_file, monkeypatch):
    monkeypatch.delenv("REMINDER_CHAT_ID", raising=False)
    reminders._write_reminders_file(
        [{"id": "once", "message": "a", "schedule": {"type": "date", "run_at": "2999-01-01"}}]
    )

    await reminders.send_custom_reminder(_agent(), "a", reminder_id="once", run_at="2999-01-01")

    assert _saved(tmp_reminders_file) == []


@pytest.mark.asyncio
async def test_reschedule_during_delivery_survives(tmp_reminders_file, monkeypatch):
    """Regression: the cleanup after delivery deleted the new schedule from the file."""
    monkeypatch.setenv("REMINDER_CHAT_ID", "123")
    agent = _agent()
    started, finish = asyncio.Event(), asyncio.Event()

    async def slow_turn(*_args):
        started.set()
        await finish.wait()
        return "Time to move the laundry."

    agent.process_message = slow_turn
    sched = AsyncIOScheduler(timezone="UTC")
    done = asyncio.Event()
    sched.add_listener(lambda _event: done.set(), EVENT_JOB_EXECUTED)
    sched.start()
    try:
        soon = _local(timedelta(milliseconds=200))
        r = reminders.add_reminder(sched, agent, "laundry", None, None, run_at=soon.isoformat())
        await asyncio.wait_for(started.wait(), 5)

        later = _local(timedelta(days=1)).isoformat()
        reminders.update_reminder(sched, agent, r["id"], run_at=later)
        finish.set()
        await asyncio.wait_for(done.wait(), 5)

        agent.bot.send_message.assert_awaited_once()
        assert [e["schedule"]["run_at"] for e in _saved(tmp_reminders_file)] == [later]
        assert sched.get_job(r["id"]) is not None
    finally:
        sched.shutdown(wait=False)


@pytest.mark.asyncio
async def test_reschedule_that_comes_due_during_delivery_is_sent(tmp_reminders_file, monkeypatch):
    """Regression: the second run was skipped, leaving an entry that never fires."""
    monkeypatch.setenv("REMINDER_CHAT_ID", "123")
    agent = _agent()
    first_started, second_started, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow_turn(*_args):
        (second_started if first_started.is_set() else first_started).set()
        await finish.wait()
        return "Time to move the laundry."

    agent.process_message = slow_turn
    sched = AsyncIOScheduler(timezone="UTC")
    runs: list[object] = []
    done = asyncio.Event()

    def _on_run(event):
        runs.append(event)
        if len(runs) == 2:
            done.set()

    sched.add_listener(_on_run, EVENT_JOB_EXECUTED)
    sched.start()
    try:
        soon = _local(timedelta(milliseconds=200)).isoformat()
        r = reminders.add_reminder(sched, agent, "laundry", None, None, run_at=soon)
        await asyncio.wait_for(first_started.wait(), 5)

        again = _local(timedelta(milliseconds=200)).isoformat()
        reminders.update_reminder(sched, agent, r["id"], run_at=again)
        await asyncio.wait_for(second_started.wait(), 5)
        finish.set()
        await asyncio.wait_for(done.wait(), 5)

        assert agent.bot.send_message.await_count == 2
        assert _saved(tmp_reminders_file) == []
        assert reminders.get_all_reminders(sched) == []
    finally:
        sched.shutdown(wait=False)


def test_recurring_reminders_do_not_overlap(tmp_reminders_file, scheduler):
    r = reminders.add_reminder(scheduler, MagicMock(), "daily", 9, 0)
    assert scheduler.get_job(r["id"]).max_instances == 1


@pytest.mark.asyncio
async def test_recurring_fire_keeps_entry(tmp_reminders_file, monkeypatch):
    monkeypatch.setenv("REMINDER_CHAT_ID", "123")
    entry = {"id": "keep", "message": "b", "schedule": {"type": "cron", "hour": 9, "minute": 0}}
    reminders._write_reminders_file([entry])

    await reminders.send_custom_reminder(_agent(), "b")

    assert _saved(tmp_reminders_file) == [entry]


# --- missed while the host slept -----------------------------------------------


async def _run_overdue(agent, entries: list[dict]) -> AsyncIOScheduler:
    """Hand overdue jobs to a live scheduler: what it finds when the host wakes up."""
    sched = AsyncIOScheduler(timezone="UTC")
    reminders.load_custom_reminders(sched, agent)
    missed = asyncio.Event()
    sched.add_listener(lambda _event: missed.set(), EVENT_JOB_MISSED)
    reminders._write_reminders_file(entries)
    for entry in entries:
        reminders._register_job(sched, agent, entry, TZ)
        late = datetime.now(ZoneInfo(TZ)) - timedelta(hours=1)
        sched.modify_job(entry["id"], next_run_time=late)
    sched.start()
    await asyncio.wait_for(missed.wait(), 5)
    await asyncio.gather(*asyncio.all_tasks() - {asyncio.current_task()})  # the notice
    return sched


@pytest.mark.asyncio
async def test_missed_one_off_is_removed_and_reported(tmp_reminders_file, monkeypatch):
    """Regression: it vanished silently and stayed listed as "Paused" for ever."""
    monkeypatch.setenv("REMINDER_CHAT_ID", "123")
    agent = _agent()
    run_at = _local(-timedelta(hours=1))
    entry = {
        "id": "once",
        "message": "take the bins out",
        "schedule": {"type": "date", "run_at": run_at.isoformat()},
    }

    sched = await _run_overdue(agent, [entry])
    try:
        assert _saved(tmp_reminders_file) == []
        assert reminders.get_all_reminders(sched) == []
        agent.process_message.assert_not_awaited()  # not delivered late
        agent.bot.send_message.assert_awaited_once()
        sent = agent.bot.send_message.await_args.kwargs
        assert sent["chat_id"] == 123
        assert sent["text"].startswith("Missed reminder: take the bins out (was due ")
    finally:
        sched.shutdown(wait=False)


@pytest.mark.asyncio
async def test_missed_recurring_reminder_is_kept(tmp_reminders_file, monkeypatch):
    monkeypatch.setenv("REMINDER_CHAT_ID", "123")
    agent = _agent()
    entry = {
        "id": "daily",
        "message": "b",
        # Not due around now, so the scheduler has one overdue run and no current one.
        "schedule": {"type": "cron", "hour": _local(timedelta(hours=12)).hour, "minute": 0},
    }

    sched = await _run_overdue(agent, [entry])
    try:
        assert _saved(tmp_reminders_file) == [entry]
        assert sched.get_job("daily").next_run_time is not None
        agent.bot.send_message.assert_not_awaited()
    finally:
        sched.shutdown(wait=False)


@pytest.mark.asyncio
async def test_missed_one_off_without_bot_is_still_removed(tmp_reminders_file):
    agent = MagicMock(bot=None)
    past = {"type": "date", "run_at": _local(-timedelta(hours=1)).isoformat()}

    sched = await _run_overdue(agent, [{"id": "once", "message": "a", "schedule": past}])
    sched.shutdown(wait=False)

    assert _saved(tmp_reminders_file) == []


# --- restore on startup ------------------------------------------------------


def test_stale_one_off_is_dropped_on_load(tmp_reminders_file, scheduler):
    stale = _local(-timedelta(hours=3)).isoformat()
    future = _local(timedelta(hours=3)).isoformat()
    reminders._write_reminders_file(
        [
            {"id": "stale", "message": "a", "schedule": {"type": "date", "run_at": stale}},
            {"id": "future", "message": "b", "schedule": {"type": "date", "run_at": future}},
        ]
    )

    reminders.load_custom_reminders(scheduler, MagicMock())

    assert [r["id"] for r in _saved(tmp_reminders_file)] == ["future"]
    assert [j.id for j in scheduler.get_jobs()] == ["future"]


def test_just_missed_one_off_still_fires_on_load(tmp_reminders_file, scheduler):
    """Within the misfire grace window (e.g. a quick restart), it's restored."""
    recent = _local(-timedelta(seconds=30)).isoformat()
    reminders._write_reminders_file(
        [{"id": "recent", "message": "a", "schedule": {"type": "date", "run_at": recent}}]
    )

    reminders.load_custom_reminders(scheduler, MagicMock())

    assert scheduler.get_job("recent") is not None
    assert [r["id"] for r in _saved(tmp_reminders_file)] == ["recent"]


# --- agent tool --------------------------------------------------------------


def _make_agent(scheduler=None, bot=None) -> SidekickAgent:
    with patch("sidekick.agent.build_llm_client"):
        agent = SidekickAgent(mcp_session=MagicMock(), scheduler=scheduler, bot=bot)
    return agent


def test_add_reminder_schema_offers_run_at():
    add = next(t for t in REMINDER_TOOL_DEFS if t["name"] == "add_reminder")
    assert "run_at" in add["input_schema"]["properties"]
    assert add["input_schema"]["required"] == ["message"]


@patch("sidekick.agent.add_reminder")
def test_agent_passes_run_at(mock_add):
    mock_add.return_value = {"id": "r1"}
    agent = _make_agent(scheduler=MagicMock(), bot=MagicMock())

    agent._handle_reminder_tool("add_reminder", {"message": "m", "run_at": "2999-01-01T09:00"})

    kwargs = mock_add.call_args.kwargs
    assert kwargs["run_at"] == "2999-01-01T09:00"
    assert kwargs["hour"] is None


@patch("sidekick.agent.add_reminder")
def test_agent_needs_time_or_run_at(mock_add):
    agent = _make_agent(scheduler=MagicMock(), bot=MagicMock())
    result = agent._handle_reminder_tool("add_reminder", {"message": "m"})
    assert "error" in result
    mock_add.assert_not_called()


def test_system_prompt_states_current_time():
    """Relative times ("in 2 hours") need the current time, not just the date."""
    agent = _make_agent()
    now = datetime.now(ZoneInfo(agent.timezone))
    prompt = agent.system_prompt()
    assert now.strftime("%A") in prompt
    assert "the time is" in prompt


@pytest.mark.asyncio
async def test_one_off_text_survives_llm_bad_request(tmp_reminders_file, monkeypatch):
    """A 400 from the LLM must deliver the reminder text, not an apology."""
    monkeypatch.setenv("REMINDER_CHAT_ID", "-100999")
    llm = MagicMock()
    llm.chat = AsyncMock(
        side_effect=anthropic.BadRequestError(message="bad", response=MagicMock(), body=None)
    )
    bot = MagicMock()
    bot.send_message = AsyncMock()
    agent = SidekickAgent(mcp_session=MagicMock(), bot=bot, llm=llm)

    await reminders.send_custom_reminder(agent, "Take the bins out", reminder_id="reminder_1")

    bot.send_message.assert_awaited_once_with(chat_id=-100999, text="Reminder: Take the bins out")


def _strict_bot():
    """A bot that, like Telegram, refuses messages over 4096 characters."""
    from telegram.error import BadRequest

    delivered = []

    async def send_message(*, text, **_kwargs):
        if len(text) > 4096:
            raise BadRequest("Message is too long")
        delivered.append(text)

    return MagicMock(send_message=send_message), delivered


@pytest.mark.asyncio
async def test_long_scheduled_messages_are_split(monkeypatch):
    monkeypatch.setenv("REMINDER_CHAT_ID", "1")
    bot, delivered = _strict_bot()
    long_text = "word " * 1000

    agent = MagicMock(bot=bot, process_message=AsyncMock(side_effect=RuntimeError("LLM down")))
    await reminders.send_custom_reminder(agent, long_text)
    assert len(delivered) == 2

    delivered.clear()
    schedule = {"type": "date", "run_at": "2026-12-01T10:00:00+00:00"}
    await reminders._send_missed_notice(agent, {"message": long_text, "schedule": schedule})
    assert len(delivered) == 2

    delivered.clear()
    events = [
        {"summary": f"{i:03d}" + "x" * 40, "start": "2026-12-01T10:00:00Z"} for i in range(90)
    ]
    monkeypatch.setattr(reminders, "_list_events", AsyncMock(return_value=events))
    await reminders.send_morning_summary(bot, MagicMock(), "1")
    assert all(e["summary"] in "".join(delivered) for e in events)


def _flaky(failures, result=None):
    """An async function that fails with a network error the first few times."""
    from telegram.error import NetworkError

    return AsyncMock(side_effect=[*[NetworkError("down")] * failures, *[result] * 3])


@pytest.mark.asyncio
async def test_one_off_survives_a_short_outage(monkeypatch, scheduler, tmp_reminders_file):
    """Also when the LLM is unreachable too, and without repeating the agent's turn."""
    monkeypatch.setenv("REMINDER_CHAT_ID", "1")
    bot = MagicMock(send_message=_flaky(3))
    agent = MagicMock(bot=bot, process_message=AsyncMock(side_effect=RuntimeError("LLM down")))

    await reminders.send_custom_reminder(agent, "Take pills")

    assert bot.send_message.await_count == 4
    assert bot.send_message.await_args.kwargs["text"] == "Reminder: Take pills"
    agent.process_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_one_off_waiting_to_be_sent_survives_a_restart(tmp_reminders_file, monkeypatch):
    monkeypatch.setenv("REMINDER_CHAT_ID", "1")
    saved = [{"id": "r1", "message": "x", "schedule": {"type": "date", "run_at": "later"}}]
    Path(tmp_reminders_file).write_text(json.dumps(saved))
    waiting = asyncio.Event()

    async def send(*_args, **_kwargs):
        waiting.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(reminders, "send_safe", send)
    agent = MagicMock(process_message=AsyncMock(return_value="x"))
    task = asyncio.create_task(reminders.send_custom_reminder(agent, "x", "r1", "later"))
    await waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _saved(tmp_reminders_file) == saved


@pytest.mark.asyncio
async def test_morning_summary_survives_a_short_outage(monkeypatch):
    bot = MagicMock(send_message=_flaky(3))
    fetch = _flaky(2, result=[{"summary": "Dentist", "start": "2026-12-01T10:00:00Z"}])
    monkeypatch.setattr(reminders, "_list_events", fetch)

    await reminders.send_morning_summary(bot, MagicMock(), "1")

    assert fetch.await_count == 3
    assert "Dentist" in bot.send_message.await_args.kwargs["text"]


@pytest.mark.asyncio
async def test_cancelled_events_and_holds_are_not_announced():
    start = (datetime.now(ZoneInfo(TZ)) + timedelta(minutes=1)).isoformat()
    events = [
        {"id": status, "summary": f"is {status}", "start": start, "status": status}
        for status in ("confirmed", "tentative", "cancelled", "hold")
    ]
    content = [MagicMock(text=json.dumps(events))]
    session = MagicMock(call_tool=AsyncMock(return_value=MagicMock(content=content)))
    bot = MagicMock(send_message=AsyncMock())

    await reminders.send_morning_summary(bot, session, "1")
    summary = bot.send_message.await_args.kwargs["text"]
    assert [e["id"] for e in events if e["summary"] in summary] == ["confirmed", "tentative"]

    bot.send_message.reset_mock()
    reminders._reminded_events.clear()
    await reminders.send_pre_event_reminders(bot, session, "1", 30)
    assert bot.send_message.await_count == 2


@pytest.mark.parametrize("enabled", [True, False])
def test_list_says_when_each_reminder_runs(scheduler, tmp_reminders_file, enabled):
    """Without the days, an edit ("add Saturday") can only overwrite them."""
    agent = MagicMock()
    weekly = reminders.add_reminder(scheduler, agent, "gym", 18, 0, day_of_week="mon,wed,fri")
    daily = reminders.add_reminder(scheduler, agent, "vitamins", 8, 30)
    later = (datetime.now(ZoneInfo(TZ)) + timedelta(days=2)).isoformat()
    once = reminders.add_reminder(scheduler, agent, "call", None, None, run_at=later)
    for r in (weekly, daily, once):
        reminders.update_reminder(scheduler, agent, r["id"], enabled=enabled)

    listed = {r["name"]: r["schedule"] for r in reminders.get_all_reminders(scheduler)}

    assert listed == {
        "gym": {"hour": 18, "minute": 0, "day_of_week": "mon,wed,fri"},
        "vitamins": {"hour": 8, "minute": 30},
        "call": {"run_at": later},
    }
