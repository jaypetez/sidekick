"""
Proactive reminder jobs using APScheduler.

Built-in jobs:
  1. morning_summary  — sends today's events each morning
  2. pre_event_check  — checks every 5 min for events about to start

Custom reminders can be added/removed/updated at runtime via chat
and are persisted to reminders.json in the config dir (see paths.py).
They are recurring (``cron`` / ``interval`` schedules) or one-off
(``date`` schedule: fires once at ``run_at``, then removes itself).
"""

import asyncio
import contextlib
import copy
import json
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Collection
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from apscheduler.events import EVENT_JOB_MISSED, JobExecutionEvent
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from telegram import Bot

from . import paths, runtime_config, timefmt
from .calendar.chronary import MAX_EVENTS, MAX_LIST_DAYS
from .mcp_client import McpConnection
from .telegram_format import escape_v2, send_markdown_v2, send_plain, send_safe

if TYPE_CHECKING:
    from .agent import SidekickAgent

logger = logging.getLogger(__name__)

REMINDERS_FILE = paths.reminders_file()

BUILTIN_IDS = {"morning_summary", "pre_event_check"}


def pre_event_paused() -> bool:
    """True if the user paused pre-event reminders, whichever source sends them.

    The scheduler can't tell us: in webhook mode (or with a lead time of 0) the
    polling job is paused too, though nobody asked for that.
    """
    return runtime_config.builtin_paused("pre_event_check")


def _pre_event_polling() -> bool:
    """True if the settings call for the 5-minute polling job to run."""
    return _pre_event_minutes() > 0 and runtime_config.pre_event_source() == "poll"


def setup_scheduler(bot: Bot | None, mcp_session: McpConnection) -> AsyncIOScheduler:
    """Create, configure, and start the scheduler. Returns the running scheduler.

    ``bot`` may be ``None`` in web-only mode (no Telegram). In that case the
    built-in jobs that need a Telegram ``Bot`` to deliver messages are skipped;
    the scheduler still runs for custom reminders that don't need delivery.
    """
    tz = runtime_config.timezone_name()
    reminder_chat_id = os.getenv("REMINDER_CHAT_ID")
    morning_time = _morning_time()
    pre_event_minutes = _pre_event_minutes()

    scheduler = AsyncIOScheduler(timezone=tz)

    if bot is None:
        logger.warning(
            "No Telegram bot attached — built-in morning summary and pre-event "
            "reminders are disabled. Custom reminders still run but cannot deliver "
            "messages until a Bot is wired up."
        )
    elif reminder_chat_id:
        hour, minute = morning_time.split(":")
        scheduler.add_job(
            send_morning_summary,
            CronTrigger(hour=int(hour), minute=int(minute), timezone=tz),
            args=[bot, mcp_session, reminder_chat_id],
            id="morning_summary",
            name="Morning calendar summary",
            misfire_grace_time=300,
            **({"next_run_time": None} if runtime_config.builtin_paused("morning_summary") else {}),
        )
        logger.info("Morning summary scheduled at %s %s", morning_time, tz)

        if pre_event_minutes > 0:
            # Registered even when paused by the user or in webhook mode, so
            # resuming or switching PRE_EVENT_SOURCE back to "poll" applies live.
            polling = runtime_config.pre_event_source() == "poll"
            user_paused = runtime_config.builtin_paused("pre_event_check")
            scheduler.add_job(
                send_pre_event_reminders,
                IntervalTrigger(minutes=5),
                args=[bot, mcp_session, reminder_chat_id, pre_event_minutes],
                id="pre_event_check",
                name="Pre-event reminder check",
                **({} if polling and not user_paused else {"next_run_time": None}),
            )
            if user_paused:
                logger.info("Pre-event check is paused by the user")
            elif polling:
                logger.info("Pre-event check every 5 min (%d min warning)", pre_event_minutes)
            else:
                logger.info(
                    "Pre-event reminders come from Chronary webhooks "
                    "(PRE_EVENT_SOURCE=webhook); polling job is paused"
                )
    else:
        logger.warning(
            "REMINDER_CHAT_ID not set — morning summary and pre-event reminders disabled. "
            "Send /get_id in your group chat to find the chat ID."
        )

    scheduler.start()
    return scheduler


def _morning_time() -> str:
    return runtime_config.get("MORNING_REMINDER_TIME") or "07:30"


def _pre_event_minutes() -> int:
    minutes = runtime_config.get_int("PRE_EVENT_REMINDER_MINUTES", 30)
    return 30 if minutes is None else minutes


_MORNING_KEYS = frozenset({"MORNING_REMINDER_TIME"})
_PRE_EVENT_KEYS = frozenset({"PRE_EVENT_REMINDER_MINUTES", "PRE_EVENT_SOURCE"})


def apply_builtin_settings(
    scheduler: AsyncIOScheduler, changed: Collection[str] = _MORNING_KEYS | _PRE_EVENT_KEYS
) -> list[str]:
    """Push the current runtime settings into the live built-in jobs.

    Called after the settings page saves any of the ``changed`` keys so they
    apply without a restart. Jobs that don't read a changed key are left alone,
    and a job the user paused stays paused.
    Returns the keys that could *not* be applied live (the pre-event check
    wasn't registered at startup because minutes was 0), so the caller can
    tell the user a restart is needed. Without a bot or REMINDER_CHAT_ID no
    built-in job exists and a restart wouldn't add one, so nothing is returned.
    """
    with _file_lock:
        if not _MORNING_KEYS.isdisjoint(changed):
            _sync_morning_summary(scheduler)
        if not _PRE_EVENT_KEYS.isdisjoint(changed):
            return _sync_pre_event_check(scheduler)
    return []


def _sync_morning_summary(scheduler: AsyncIOScheduler) -> None:
    """Make the live job match the saved time and the user's pause."""
    if scheduler.get_job("morning_summary") is None:
        return
    hour, minute = _morning_time().split(":")
    trigger = CronTrigger(
        hour=int(hour), minute=int(minute), timezone=runtime_config.timezone_name()
    )
    if runtime_config.builtin_paused("morning_summary"):
        # Not reschedule_job: that sets a next run, which would un-pause it.
        scheduler.modify_job("morning_summary", trigger=trigger, next_run_time=None)
    else:
        scheduler.reschedule_job("morning_summary", trigger=trigger)


def _sync_pre_event_check(scheduler: AsyncIOScheduler) -> list[str]:
    """Same for the pre-event job; returns keys that need a restart to apply."""
    minutes = _pre_event_minutes()
    polling = _pre_event_polling()
    job = scheduler.get_job("pre_event_check")
    if job is None:
        # The morning job is registered whenever built-in reminders are active at all.
        builtins_active = scheduler.get_job("morning_summary") is not None
        return ["PRE_EVENT_REMINDER_MINUTES"] if polling and builtins_active else []
    if not polling or pre_event_paused():
        # Lead time 0, Chronary webhooks deliver pre-event reminders now, or
        # the user paused them.
        scheduler.pause_job("pre_event_check")
    else:
        bot, mcp_session, chat_id = job.args[:3]
        scheduler.modify_job("pre_event_check", args=[bot, mcp_session, chat_id, minutes])
        if job.next_run_time is None:
            scheduler.resume_job("pre_event_check")
    return []


# ------------------------------------------------------------------
# Custom reminder management (runtime, persisted to JSON)
# ------------------------------------------------------------------


class RemindersFileError(RuntimeError):
    """The reminders file exists but could not be read (permissions, I/O).

    Raised instead of returning ``[]`` so a read-modify-write never
    overwrites reminders it failed to load.
    """


# Serializes read-modify-write of reminders.json. Chat tool calls run on the
# event loop while the web dashboard calls in from executor threads, so
# without this two concurrent edits silently lose one of them. Also held while
# a built-in job is brought in line with its saved state, for the same reason.
_file_lock = threading.RLock()


def _read_reminders_file() -> list[dict[str, Any]]:
    """Read reminders from the JSON file. Returns ``[]`` if it doesn't exist.

    A file that exists but doesn't parse is moved aside to
    ``reminders.json.corrupt-<ts>`` (and logged) rather than treated as
    empty-and-overwritable, so a crash mid-write can never silently erase
    every saved reminder. Unreadable files raise :class:`RemindersFileError`.
    """
    path = Path(REMINDERS_FILE)
    with _file_lock:
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise RemindersFileError(f"cannot read {path}: {exc}") from exc
        try:
            data: Any = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            data = None
        if isinstance(data, list):
            return data
        quarantine = path.with_name(f"{path.name}.corrupt-{int(time.time())}")
        try:
            path.replace(quarantine)
        except OSError:
            logger.exception("Could not move aside corrupt reminders file %s", path)
            raise RemindersFileError(f"{path} is corrupt and could not be moved aside") from None
        logger.error("Reminders file %s was corrupt; moved it to %s", path, quarantine)
        return []


def _write_reminders_file(reminders: list[dict[str, Any]]) -> None:
    """Atomically write the reminders list, owner-only (0600) from creation.

    Writes a temp file in the same directory and ``os.replace``s it over the
    real one, so readers see either the old or the new list — never a
    truncated file.
    """
    path = Path(REMINDERS_FILE)
    with _file_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".reminders-", suffix=".json", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(reminders, indent=2))
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                logger.debug("Could not chmod %s — non-POSIX filesystem?", tmp)
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise


_REMINDER_REQUIRED_KEYS = {"id", "message", "schedule"}
# Entries saved by older versions have a "chat_id" that was never used.
_REMINDER_ALLOWED_KEYS = _REMINDER_REQUIRED_KEYS | {"chat_id", "enabled"}


def _validate_reminder(payload: Any) -> dict[str, Any] | None:
    """Return a sanitized reminder dict, or None if the payload is invalid.

    Drops unknown top-level keys so we don't silently round-trip attacker
    data through the file. Logs a warning describing the rejection rather
    than raising — load_custom_reminders is called at startup and a single
    bad entry must not bring the bot down.
    """
    if not isinstance(payload, dict):
        logger.warning("Reminder entry is not an object: %r", payload)
        return None
    missing = _REMINDER_REQUIRED_KEYS - payload.keys()
    if missing:
        logger.warning("Reminder %r missing required keys: %s", payload.get("id"), sorted(missing))
        return None
    if not isinstance(payload["id"], str) or not payload["id"]:
        logger.warning("Reminder has non-string or empty id: %r", payload.get("id"))
        return None
    if not isinstance(payload["message"], str):
        logger.warning("Reminder %s has non-string message", payload["id"])
        return None
    schedule = payload["schedule"]
    if not isinstance(schedule, dict) or "type" not in schedule:
        logger.warning("Reminder %s has invalid schedule", payload["id"])
        return None
    try:
        _build_trigger(schedule, "UTC", allow_past=True)
    except (ValueError, TypeError, KeyError) as exc:
        logger.warning("Reminder %s has invalid schedule: %s", payload["id"], exc)
        return None
    unknown = payload.keys() - _REMINDER_ALLOWED_KEYS
    if unknown:
        logger.warning("Reminder %s has unknown keys (dropped): %s", payload["id"], sorted(unknown))
    return {k: payload[k] for k in payload.keys() & _REMINDER_ALLOWED_KEYS}


def load_custom_reminders(scheduler: AsyncIOScheduler, agent: "SidekickAgent") -> None:
    """Load saved custom reminders and register them with the scheduler.

    Also starts watching for one-offs missed while the process is running
    (see :func:`_handle_missed_job`).
    """
    scheduler.add_listener(lambda event: _handle_missed_job(agent, event), EVENT_JOB_MISSED)
    try:
        reminders = _read_reminders_file()
    except RemindersFileError:
        logger.exception("Custom reminders not loaded")
        return
    tz = runtime_config.timezone_name()
    stale: set[str] = set()
    for raw in reminders:
        r = _validate_reminder(raw)
        if r is None:
            continue
        if _is_stale_one_off(r["schedule"]):
            # Missed while the bot was down, past the grace window: firing it
            # now would be wrong ("take the bins out" at noon), so drop it.
            logger.warning(
                "Dropping one-off reminder %s: its time (%s) passed while the bot was down",
                r["id"],
                r["schedule"]["run_at"],
            )
            stale.add(r["id"])
            continue
        if not r.get("enabled", True):
            continue
        try:
            _register_job(scheduler, agent, r, tz)
            logger.info("Restored custom reminder: %s", r["id"])
        except Exception:
            logger.exception("Failed to restore reminder %s", r.get("id"))
    if stale:
        _drop_reminders(stale)


# How late a job may still run. Also the cut-off for restoring a one-off
# reminder whose time passed while the bot was down.
MISFIRE_GRACE_SECONDS = 300


def _parse_run_at(value: Any, tz: str) -> datetime:
    """Parse an ISO-8601 ``run_at``; a value without an offset is local to ``tz``."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"run_at must be an ISO-8601 date-time string, got {value!r}")
    try:
        when = datetime.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValueError(f"run_at is not a valid ISO-8601 date-time: {value!r}") from exc
    if when.tzinfo is None:
        when = when.replace(tzinfo=ZoneInfo(tz))
    try:
        # Room to convert it to any timezone, which the scheduler will do.
        when.astimezone(UTC) + timedelta(days=2)
    except OverflowError as exc:
        raise ValueError(f"run_at is out of range: {value!r}") from exc
    return when


def _is_stale_one_off(schedule: dict[str, Any]) -> bool:
    """True for a ``date`` schedule more than the grace window in the past."""
    if schedule.get("type") != "date":
        return False
    when = _parse_run_at(schedule.get("run_at"), runtime_config.timezone_name())
    return when < datetime.now(when.tzinfo) - timedelta(seconds=MISFIRE_GRACE_SECONDS)


def _drop_reminders(ids: set[str]) -> None:
    """Remove the given reminder ids from the file (missing ids are ignored)."""
    with _file_lock:
        try:
            reminders = _read_reminders_file()
        except RemindersFileError:
            logger.exception("Could not drop reminders %s", sorted(ids))
            return
        kept = [r for r in reminders if not (isinstance(r, dict) and r.get("id") in ids)]
        if len(kept) != len(reminders):
            _write_reminders_file(kept)


def _handle_missed_job(agent: "SidekickAgent", event: JobExecutionEvent) -> None:
    """Clean up a one-off the scheduler skipped for being too late, and say so.

    Happens when the host sleeps past its time. APScheduler drops the job
    without calling it, so ``send_custom_reminder`` can't remove the entry.
    """
    with _file_lock:
        try:
            reminders = _read_reminders_file()
        except RemindersFileError:
            logger.exception("Could not clean up missed reminder %s", event.job_id)
            return
        entry = next(
            (r for r in reminders if isinstance(r, dict) and r.get("id") == event.job_id), None
        )
        # Recurring reminders just wait for their next run, and a one-off
        # that was rescheduled in the meantime is no longer stale.
        if entry is None or not _is_stale_one_off(entry["schedule"]):
            return
        _drop_reminders({event.job_id})
    logger.warning("One-off reminder %s was missed and removed", event.job_id)
    task = asyncio.get_running_loop().create_task(_send_missed_notice(agent, entry))
    _notice_tasks.add(task)
    task.add_done_callback(_notice_tasks.discard)


# Strong references: the event loop only keeps weak ones to running tasks.
_notice_tasks: set[asyncio.Task[None]] = set()


# Waits between attempts to send a scheduled message, or to load the events for
# the morning summary: about four minutes, so a router restart loses nothing.
SEND_RETRY_DELAYS_SECONDS = (5.0, 15.0, 30.0, 60.0, 120.0)


async def _send_missed_notice(agent: "SidekickAgent", reminder: dict[str, Any]) -> None:
    chat_id = os.getenv("REMINDER_CHAT_ID")
    if agent.bot is None or not chat_id:
        return
    tz = runtime_config.timezone_name()
    due = _parse_run_at(reminder["schedule"]["run_at"], tz).astimezone(ZoneInfo(tz))
    text = (
        f"Missed reminder: {reminder['message']} "
        f"(was due {due.strftime('%a %b %d')}, {timefmt.clock(due)})"
    )
    try:
        await send_plain(agent.bot, int(chat_id), text, retry_delays=SEND_RETRY_DELAYS_SECONDS)
    except Exception:
        logger.exception("Failed to send missed-reminder notice to chat %s", chat_id)


def _drop_fired_one_off(reminder_id: str, run_at: str | None) -> None:
    """Remove a one-off's entry, unless it was rescheduled since ``run_at`` fired."""
    with _file_lock:
        try:
            reminders = _read_reminders_file()
        except RemindersFileError:
            logger.exception("Could not drop reminder %s", reminder_id)
            return
        for r in reminders:
            if isinstance(r, dict) and r.get("id") == reminder_id:
                if r["schedule"].get("run_at") != run_at:
                    logger.info("One-off reminder %s fired and was rescheduled", reminder_id)
                    return
                _drop_reminders({reminder_id})
                logger.info("One-off reminder %s fired and was removed", reminder_id)
                return


def _build_trigger(
    schedule: dict[str, Any], tz: str, *, allow_past: bool = False
) -> CronTrigger | IntervalTrigger | DateTrigger:
    """Build (and thereby validate) the trigger for a schedule dict.

    Raises ``ValueError`` for anything out of range — hour 0-23, minute
    0-59, a day_of_week APScheduler can't parse, interval < 1 minute, a
    one-off ``run_at`` that is unparseable or (unless ``allow_past``) already
    past — so callers can validate *before* touching the file or the
    scheduler.
    """
    stype = schedule.get("type")
    if stype == "date":
        when = _parse_run_at(schedule.get("run_at"), tz)
        if not allow_past and when <= datetime.now(when.tzinfo):
            raise ValueError(f"run_at {when.isoformat()} is in the past")
        return DateTrigger(run_date=when)
    if stype == "cron":
        hour, minute = schedule.get("hour"), schedule.get("minute")
        if not isinstance(hour, int) or isinstance(hour, bool) or not 0 <= hour <= 23:
            raise ValueError(f"hour must be an integer 0-23, got {hour!r}")
        if not isinstance(minute, int) or isinstance(minute, bool) or not 0 <= minute <= 59:
            raise ValueError(f"minute must be an integer 0-59, got {minute!r}")
        return CronTrigger(
            hour=hour,
            minute=minute,
            day_of_week=schedule.get("day_of_week"),
            timezone=tz,
        )
    if stype == "interval":
        minutes = schedule.get("interval_minutes")
        if not isinstance(minutes, int) or isinstance(minutes, bool) or minutes < 1:
            raise ValueError(f"interval_minutes must be a positive integer, got {minutes!r}")
        return IntervalTrigger(minutes=minutes)
    raise ValueError(f"Unknown schedule type: {stype!r}")


def _register_job(
    scheduler: AsyncIOScheduler,
    agent: "SidekickAgent",
    reminder: dict[str, Any],
    tz: str,
) -> None:
    """Register (or replace) a single custom reminder as an APScheduler job."""
    schedule = reminder["schedule"]
    one_off = schedule.get("type") == "date"
    scheduler.add_job(
        send_custom_reminder,
        # A restored one-off may be up to the grace window late: let it fire.
        _build_trigger(schedule, tz, allow_past=one_off),
        args=[agent, reminder["message"]],
        # A one-off removes its own entry from the file once it has fired.
        kwargs={"reminder_id": reminder["id"], "run_at": schedule["run_at"]} if one_off else {},
        id=reminder["id"],
        name=reminder.get("message", "Custom reminder"),
        replace_existing=True,
        misfire_grace_time=MISFIRE_GRACE_SECONDS,
        # A one-off moved to a time that comes while it is still being delivered
        # must run too: APScheduler drops a job over the limit for good. Recurring
        # reminders skip the overlapping run and wait for the next one.
        max_instances=10 if one_off else 1,
    )


# Internal chat_id used for processing reminders through the agent.
# Keeps reminder tool calls out of real user conversation history. Using a
# non-numeric sentinel prevents collisions with real Telegram chat ids
# (Telegram ids are always ints, often negative for groups).
_REMINDER_CHAT_ID: str = "__sidekick_reminder__"


async def send_custom_reminder(
    agent: "SidekickAgent",
    message: str,
    reminder_id: str | None = None,
    run_at: str | None = None,
) -> None:
    """Process a reminder through the agent so Claude can call tools.

    The message is sent to Claude as if a user said it, so Claude can call
    tools (e.g. list_events) and return a real answer. The response is sent
    to REMINDER_CHAT_ID. Falls back to sending the raw message if agent
    processing fails or produces no text (or is cut off before any).

    ``reminder_id`` and ``run_at`` are passed only for one-off reminders:
    their entry is removed from the file after this run, whether or not
    delivery worked (APScheduler has already dropped the job itself). If the
    entry no longer says ``run_at``, the reminder was rescheduled while this
    run was being delivered, so it is kept. So is a reminder whose delivery was
    interrupted by a shutdown: it is delivered after a quick restart.
    """
    interrupted = False
    try:
        await _deliver_custom_reminder(agent, message)
    except asyncio.CancelledError:
        interrupted = True
        raise
    finally:
        if reminder_id is not None and not interrupted:
            _drop_fired_one_off(reminder_id, run_at)


async def _deliver_custom_reminder(agent: "SidekickAgent", message: str) -> None:
    from .agent import (  # lazy: agent imports this module
        CUT_OFF_NOTE,
        NO_RESPONSE,
        REFUSED_AFTER_TOOLS_NOTE,
        REFUSED_NOTE,
    )

    chat_id_str = os.getenv("REMINDER_CHAT_ID")
    if not chat_id_str:
        logger.warning("REMINDER_CHAT_ID not set — skipping custom reminder: %s", message)
        return
    chat_id = int(chat_id_str)
    bot = agent.bot
    if bot is None:
        logger.warning("Agent has no bot attached — skipping reminder: %s", message)
        return
    # A fresh history key per run: two reminders firing at the same minute
    # must not share (and interleave) one conversation.
    run_chat_id = f"{_REMINDER_CHAT_ID}:{uuid.uuid4().hex}"
    send: Callable[..., Awaitable[Any]] = send_safe
    try:
        response = await agent.process_message(run_chat_id, message)
        if response in (NO_RESPONSE, CUT_OFF_NOTE, REFUSED_NOTE, REFUSED_AFTER_TOOLS_NOTE):
            # Nothing to deliver from the model; the reminder text still matters.
            response = f"Reminder: {message}"
    except Exception:
        logger.exception("Agent failed to process reminder, sending raw message")
        response, send = f"Reminder: {message}", send_plain
    finally:
        agent.clear_history(run_chat_id)
    try:
        # Only the sending is repeated, never the agent's turn: it may have
        # called tools.
        await send(bot, chat_id, response, retry_delays=SEND_RETRY_DELAYS_SECONDS)
    except Exception:
        logger.exception("Failed to send reminder to chat %s", chat_id)


def _weekday_names(day_of_week: str) -> str:
    """Return ``day_of_week``, refusing numbers.

    APScheduler counts from Monday = 0 and cron from Sunday = 0, so "1-5" would
    run Tuesday to Saturday. Checked only for new values: a stored reminder keeps
    the days it has been running on.
    """
    if any(c.isdigit() for c in str(day_of_week)):
        raise ValueError(
            f"day_of_week must use names, such as mon-fri or sat,sun, not numbers: {day_of_week!r}"
        )
    return day_of_week


def add_reminder(
    scheduler: AsyncIOScheduler,
    agent: "SidekickAgent",
    message: str,
    hour: int | None,
    minute: int | None,
    day_of_week: str | None = None,
    interval_minutes: int | None = None,
    run_at: str | None = None,
) -> dict[str, Any]:
    """Add a new custom reminder. Returns the reminder dict.

    With ``run_at`` (ISO-8601; no offset means the configured timezone) the
    reminder is one-off and ``hour``/``minute`` are ignored. Otherwise it
    recurs: every ``interval_minutes``, or daily / on ``day_of_week`` at
    ``hour:minute``.

    Raises ``ValueError`` (before anything is saved) for an invalid schedule.
    """
    # uuid, not int(time.time()): two reminders created in the same second
    # ("remind me at 8 and at 5") used to share an id, so the second job
    # replaced the first in the scheduler.
    reminder_id = f"reminder_{uuid.uuid4().hex[:12]}"
    tz = runtime_config.timezone_name()

    schedule: dict[str, Any]
    if run_at:
        # Store the resolved, offset-aware time so a later TIMEZONE change
        # can't move a reminder that was set for a specific moment.
        schedule = {"type": "date", "run_at": _parse_run_at(run_at, tz).isoformat()}
    elif interval_minutes:
        schedule = {"type": "interval", "interval_minutes": interval_minutes}
    else:
        schedule = {"type": "cron", "hour": hour, "minute": minute}
        if day_of_week is not None and day_of_week != "":
            schedule["day_of_week"] = _weekday_names(day_of_week)

    reminder: dict[str, Any] = {
        "id": reminder_id,
        "message": message,
        "schedule": schedule,
        "enabled": True,
    }

    _build_trigger(schedule, tz)  # validates (and rejects a past run_at) first
    with _file_lock:
        _register_job(scheduler, agent, reminder, tz)
        try:
            reminders = _read_reminders_file()
            reminders.append(reminder)
            _write_reminders_file(reminders)
        except Exception:
            # Don't leave a scheduled job that won't survive a restart.
            with contextlib.suppress(Exception):
                scheduler.remove_job(reminder_id)
            raise

    logger.info("Added custom reminder: %s", reminder_id)
    return reminder


def _update_builtin(
    scheduler: AsyncIOScheduler,
    reminder_id: str,
    hour: int | None,
    minute: int | None,
    enabled: bool | None,
    tz: str,
) -> dict[str, Any]:
    """Save a built-in's new time / paused state, then apply it to the live job.

    The time is the ``MORNING_REMINDER_TIME`` setting, so chat, the API and the
    Settings page all edit one value and it survives a restart.
    """
    job = scheduler.get_job(reminder_id)
    if not job:
        return {"error": f"Built-in reminder '{reminder_id}' is not active"}

    new_time: str | None = None
    if hour is not None or minute is not None:
        if not isinstance(job.trigger, CronTrigger):
            raise ValueError(
                f"'{reminder_id}' runs on an interval, not at a time of day; "
                "change PRE_EVENT_REMINDER_MINUTES in settings instead"
            )
        old_hour, old_minute = _morning_time().split(":")
        new_hour = hour if hour is not None else int(old_hour)
        new_minute = minute if minute is not None else int(old_minute)
        _build_trigger({"type": "cron", "hour": new_hour, "minute": new_minute}, tz)
        new_time = f"{new_hour:02d}:{new_minute:02d}"
    if enabled and reminder_id == "pre_event_check" and _pre_event_minutes() <= 0:
        raise ValueError(
            "Pre-event reminders are off because PRE_EVENT_REMINDER_MINUTES is 0; "
            "set a lead time in settings to turn them on"
        )

    try:
        if new_time is not None:
            runtime_config.set_value("MORNING_REMINDER_TIME", new_time)
        if enabled is not None:
            runtime_config.set_builtin_paused(reminder_id, not enabled)
    finally:
        # Even if the second write failed, so the job matches what was saved.
        if reminder_id == "morning_summary":
            _sync_morning_summary(scheduler)
        else:
            _sync_pre_event_check(scheduler)
    return {"status": "paused" if enabled is False else "updated", "id": reminder_id}


def update_reminder(
    scheduler: AsyncIOScheduler,
    agent: "SidekickAgent",
    reminder_id: str,
    message: str | None = None,
    hour: int | None = None,
    minute: int | None = None,
    day_of_week: str | None = None,
    enabled: bool | None = None,
    run_at: str | None = None,
) -> dict[str, Any]:
    """Update an existing reminder (built-in or custom).

    ``run_at`` reschedules a custom reminder as one-off at that time.
    ``hour``/``minute``/``day_of_week`` don't apply to a one-off reminder,
    and ``message``/``day_of_week`` don't apply to a built-in one.

    Returns ``{"status": ...}`` or ``{"error": ...}`` when the id is unknown.
    Raises ``ValueError`` for an invalid new schedule — validated *before*
    the file or the live job is touched, so a bad edit can no longer delete
    the reminder.
    """
    tz = runtime_config.timezone_name()

    if reminder_id in BUILTIN_IDS:
        if run_at is not None:
            raise ValueError("Built-in reminders can't be made one-off")
        if message or day_of_week:
            raise ValueError(
                f"The message and days of built-in reminder '{reminder_id}' can't be changed; "
                "nothing was updated. Add a custom reminder for a different message or days"
            )
        with _file_lock:
            return _update_builtin(scheduler, reminder_id, hour, minute, enabled, tz)

    with _file_lock:
        reminders = _read_reminders_file()
        index = next(
            (
                i
                for i, r in enumerate(reminders)
                if isinstance(r, dict) and r.get("id") == reminder_id
            ),
            None,
        )
        if index is None:
            return {"error": f"Reminder '{reminder_id}' not found"}

        updated = copy.deepcopy(reminders[index])
        if message is not None:
            if not message.strip():
                raise ValueError("message can't be blank")
            updated["message"] = message
        if run_at is not None:
            updated["schedule"] = {
                "type": "date",
                "run_at": _parse_run_at(run_at, tz).isoformat(),
            }
        schedule = updated.setdefault("schedule", {})
        if schedule.get("type") == "date" and (
            hour is not None or minute is not None or day_of_week is not None
        ):
            raise ValueError(
                "This is a one-off reminder: change its time with run_at, "
                "not hour/minute/day_of_week"
            )
        if hour is not None:
            schedule["hour"] = hour
        if minute is not None:
            schedule["minute"] = minute
        if day_of_week is not None:
            schedule["day_of_week"] = _weekday_names(day_of_week)
        if enabled is not None:
            updated["enabled"] = enabled

        _build_trigger(schedule, tz)  # raises ValueError before any change

        previous = reminders[index]
        reminders[index] = updated
        _write_reminders_file(reminders)

        if updated.get("enabled", True):
            try:
                _register_job(scheduler, agent, updated, tz)  # replace_existing
            except Exception:
                reminders[index] = previous  # or it would come back broken after a restart
                _write_reminders_file(reminders)
                raise
        elif scheduler.get_job(reminder_id) is not None:
            scheduler.remove_job(reminder_id)

    logger.info("Updated custom reminder: %s", reminder_id)
    return {"status": "updated", "id": reminder_id}


def remove_reminder(scheduler: AsyncIOScheduler, reminder_id: str) -> dict[str, Any]:
    """Remove a custom reminder by exact id.

    Built-in reminders cannot be removed (disable instead). There is
    deliberately no fuzzy fallback: matching "a" against message text used
    to delete an arbitrary reminder.
    """
    if reminder_id in BUILTIN_IDS:
        return {
            "error": f"Cannot remove built-in reminder '{reminder_id}'. "
            "Use update_reminder with enabled=false to disable it."
        }

    with _file_lock:
        reminders = _read_reminders_file()
        kept = [r for r in reminders if not (isinstance(r, dict) and r.get("id") == reminder_id)]
        if len(kept) == len(reminders):
            return {"error": f"Reminder '{reminder_id}' not found"}
        _write_reminders_file(kept)
        if scheduler.get_job(reminder_id) is not None:
            scheduler.remove_job(reminder_id)

    logger.info("Removed custom reminder: %s", reminder_id)
    return {"status": "removed", "id": reminder_id}


_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _schedule_info(reminder: dict[str, Any]) -> dict[str, Any]:
    """The saved schedule without its ``type``, which is reported separately.

    Old reminders can hold numbered days, which APScheduler counts from Monday
    and cron from Sunday, so those are given by name.
    """
    info = {k: v for k, v in reminder["schedule"].items() if k != "type"}
    days = info.get("day_of_week")
    if days is not None and "/" not in str(days):
        info["day_of_week"] = re.sub(r"\b[0-6]\b", lambda m: _WEEKDAYS[int(m[0])], str(days))
    return info


def get_all_reminders(scheduler: AsyncIOScheduler) -> list[dict[str, Any]]:
    """Return info about all active scheduled jobs.

    ``schedule`` says when a reminder runs (``hour``, ``minute``,
    ``day_of_week``, ``run_at`` or ``interval_minutes``, as far as they apply).
    """
    jobs = scheduler.get_jobs()
    try:
        file_reminders = _read_reminders_file()
    except RemindersFileError:
        logger.exception("Could not read the saved reminders")
        file_reminders = []
    saved = {r["id"]: r for r in map(_validate_reminder, file_reminders) if r is not None}
    result: list[dict[str, Any]] = []
    for job in jobs:
        info: dict[str, Any] = {
            "id": job.id,
            "name": job.name,
            "next_run": job.next_run_time.isoformat() if job.next_run_time else None,
            "paused": job.next_run_time is None,
        }
        if job.id == "pre_event_check" and runtime_config.pre_event_source() == "webhook":
            # The polling job never runs in this mode; report the alerts' state.
            info["paused"] = pre_event_paused() or _pre_event_minutes() <= 0
        # Extract schedule details from trigger
        if isinstance(job.trigger, CronTrigger):
            info["type"] = "cron"
        elif isinstance(job.trigger, IntervalTrigger):
            info["type"] = "interval"
            info["interval_seconds"] = int(job.trigger.interval.total_seconds())
        elif isinstance(job.trigger, DateTrigger):
            info["type"] = "once"
        if job.id == "morning_summary":
            hour, minute = _morning_time().split(":")
            info["schedule"] = {"hour": int(hour), "minute": int(minute)}
        elif job.id in saved:
            info["schedule"] = _schedule_info(saved[job.id])
        result.append(info)

    # Also include disabled custom reminders from the file
    active_ids = {j.id for j in jobs}
    for r in saved.values():
        if r["id"] not in active_ids:
            result.append(
                {
                    "id": r["id"],
                    "name": r.get("message", ""),
                    "next_run": None,
                    "paused": True,
                    "type": "once" if r["schedule"]["type"] == "date" else r["schedule"]["type"],
                    "schedule": _schedule_info(r),
                }
            )

    return result


# ------------------------------------------------------------------
# Built-in reminder functions
# ------------------------------------------------------------------


# A hung Chronary call must not wedge the job: APScheduler won't start the
# next 5-minute check while the previous run is still in flight.
MCP_CALL_TIMEOUT_SECONDS = 30


async def _list_events(
    mcp_session: McpConnection, first_day: str, last_day: str, **extra: Any
) -> list[dict[str, Any]]:
    result = await asyncio.wait_for(
        mcp_session.call_tool(
            "list_events", {"start_date": first_day, "end_date": last_day, **extra}
        ),
        MCP_CALL_TIMEOUT_SECONDS,
    )
    # A cancelled event isn't happening, and a hold is only a placeholder that
    # Chronary drops within minutes. Chronary's own alerts skip both as well.
    return [
        e
        for e in _events_from_tool_result(result.content)
        if e.get("status") not in ("cancelled", "hold")
    ]


async def send_morning_summary(bot: Bot, mcp_session: McpConnection, chat_id: str) -> None:
    """Fetch today's events and send a morning briefing."""
    tz = runtime_config.timezone_name()
    today = datetime.now(ZoneInfo(tz)).date().isoformat()
    for delay in (*SEND_RETRY_DELAYS_SECONDS, None):
        try:
            events = await _list_events(mcp_session, today, today)
            break
        except Exception:
            logger.exception("Failed to fetch events for morning summary")
            if delay is None:
                return
        await asyncio.sleep(delay)

    if not events:
        text = f"Good morning! No events on the calendar for today ({today})."
    else:
        lines = [f"Good morning! Here's what's on the calendar today ({today}):\n"]
        for e in events:
            began = None if e.get("all_day") else timefmt.to_local(e.get("start") or "", tz)
            if e.get("all_day"):
                start = "all day"
            elif began is not None and began.date().isoformat() < today:
                start = f"in progress since {began.strftime('%a %b %d')}"
            else:
                start = _format_time(e.get("start", ""), tz)
            lines.append(f"• {e.get('summary') or '(untitled)'} — {start}")
        text = "\n".join(lines)

    try:
        await send_plain(bot, int(chat_id), text, retry_delays=SEND_RETRY_DELAYS_SECONDS)
    except Exception:
        logger.exception("Failed to send morning summary to chat %s", chat_id)


# Pre-event reminders already sent: "<event id>@<start>" → start time. Keyed
# on the start too, so an event moved to a new time gets a fresh reminder.
# Entries are dropped only once the event has started — never because a
# fetch failed or returned a truncated list (which used to empty the set and
# re-send every reminder still inside the window).
_reminded_events: dict[str, datetime] = {}


async def send_pre_event_reminders(
    bot: Bot, mcp_session: McpConnection, chat_id: str, minutes_before: int
) -> None:
    """Check for events starting within `minutes_before` minutes and notify once."""
    tz_name = runtime_config.timezone_name()
    now = datetime.now(tz=ZoneInfo(tz_name))
    # list_events refuses a year or more, which would stop every alert.
    minutes = min(minutes_before, (MAX_LIST_DAYS - 2) * 24 * 60)
    window_end = now + timedelta(minutes=minutes + 5)

    for key in [k for k, start in _reminded_events.items() if start < now]:
        del _reminded_events[key]

    try:
        # Through the day the window ends on: an event just after midnight, or a
        # lead time of many hours, needs tomorrow's events too. The list begins
        # with today's past events, so ask for as many as possible.
        events = await _list_events(
            mcp_session,
            now.date().isoformat(),
            window_end.date().isoformat(),
            max_results=MAX_EVENTS,
        )
    except Exception:
        logger.exception("Failed to fetch events for pre-event check")
        return

    for event in events:
        event_id = event.get("id")
        start_str = event.get("start") or ""
        # All-day events start at midnight UTC ("2026-11-19T00:00:00Z"), so only
        # the flag identifies them.
        if not event_id or event.get("all_day") or "T" not in start_str:
            continue

        try:
            start_dt = datetime.fromisoformat(start_str)
            if start_dt.tzinfo is None:
                start_dt = start_dt.replace(tzinfo=ZoneInfo(tz_name))
        except ValueError:
            continue

        key = f"{event_id}@{start_dt.isoformat()}"
        if key in _reminded_events or not now <= start_dt <= window_end:
            continue

        mins_away = int((start_dt - now).total_seconds() / 60)
        title = str(event.get("summary") or "(untitled)")
        try:
            # Escape the title: a "_" or "*" in it used to make Telegram
            # reject the message, so the reminder was never delivered and
            # was retried (and failed) every 5 minutes.
            await send_markdown_v2(
                bot,
                int(chat_id),
                f"Reminder: *{escape_v2(title)}* starts in {mins_away} minutes\\!",
                plain_text=f"Reminder: {title} starts in {mins_away} minutes!",
            )
        except Exception:
            logger.exception("Failed to send pre-event reminder for event %s", event_id)
            continue
        _reminded_events[key] = start_dt
        logger.info("Sent pre-event reminder for event %s", event_id)


def _events_from_tool_result(content: list[Any]) -> list[dict[str, Any]]:
    """Pull the JSON-encoded event list out of an MCP tool-call result.

    Raises ``ValueError`` when the server reported an error (it returns
    ``{"error": ...}`` as ordinary text rather than failing the call) or
    sent anything other than a list — callers must not mistake a failed
    fetch for "no events today".
    """
    if not content:
        return []
    first = content[0]
    text = getattr(first, "text", None)
    if not text:
        return []
    parsed: Any = json.loads(text)
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict) and isinstance(parsed.get("events"), list):
        return list(parsed["events"])  # cut short: there were more events than asked for
    if isinstance(parsed, dict) and "error" in parsed:
        raise ValueError(f"list_events failed: {parsed['error']}")
    raise ValueError(f"list_events returned {type(parsed).__name__}, expected a list")


def _format_time(iso_str: str, tz_name: str | None = None) -> str:
    """Format an ISO datetime as a wall-clock time in the user's timezone.

    Always converts: Chronary times are UTC, and printing the UTC clock showed
    a 6:40 PM Pacific event as "2:40 AM".
    """
    if not iso_str:
        return "unknown time"
    if "T" not in iso_str:
        return iso_str  # all-day event, return date as-is
    local = timefmt.to_local(iso_str, tz_name or runtime_config.timezone_name())
    return timefmt.clock(local) if local is not None else iso_str
