"""Chronary webhook handling: verify, parse, dedupe, and format reminders.

Chronary can *push* an ``event.reminder`` webhook a set number of minutes
before each confirmed event (per-event ``reminders`` or the calendar's
``default_reminders``), instead of Sidekick polling every 5 minutes.

Wire format (docs.chronary.ai/api-reference/webhooks):

* Body: a flat JSON payload —
  ``event_id, calendar_id, title, start_time, end_time, reminder_minutes``
  and ``occurrence_start`` for recurring instances.
* Headers: ``X-Chronary-Event-Type``, ``X-Delivery-Id`` (stable across
  retries — the idempotency key), ``X-Timestamp``, ``X-Chronary-Test: 1`` on
  test sends, and ``X-Signature-V2`` (HMAC-SHA256 over the timestamp,
  delivery id, event type, test flag, replay id and body). The SDK
  (chronary >= 0.14) verifies only v2; the deprecated v1 ``X-Signature``,
  which covered just ``{timestamp}.{body}``, is ignored.
* Success is any 2xx within 10 s; anything else is retried with backoff.
* Subscriptions are org-wide, so deliveries for *other* calendars arrive
  too and must be ignored.

This module is framework-free; ``web/handlers/webhooks.py`` adapts it to
aiohttp.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from . import paths

logger = logging.getLogger(__name__)

WEBHOOK_PATH = "/webhooks/chronary"
REMINDER_EVENT_TYPE = "event.reminder"

# Chronary's documented replay window; the SDK default is the same.
SIGNATURE_TOLERANCE_SECONDS = 300

# Deliveries are tiny; anything bigger is not from Chronary.
MAX_BODY_BYTES = 64 * 1024

# Chronary retries for up to ~12 h on paid plans; keep ids well past that.
DELIVERY_RETENTION_SECONDS = 7 * 24 * 3600


class InvalidPayload(ValueError):
    """Signature was valid but the body isn't a reminder we can use."""


@dataclass(frozen=True)
class ReminderNotice:
    delivery_id: str
    event_id: str
    calendar_id: str | None
    title: str
    start_time: datetime
    reminder_minutes: int | None
    occurrence_start: str | None
    is_test: bool
    all_day: bool = False


def _header(headers: Mapping[str, str], name: str) -> str | None:
    value = headers.get(name)
    if value is None:
        lowered = name.lower()
        for key, val in headers.items():
            if key.lower() == lowered:
                return val
    return value


def _parse_time(value: Any) -> datetime:
    if not isinstance(value, str) or not value:
        raise InvalidPayload("start_time missing")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise InvalidPayload(f"start_time not ISO-8601: {value!r}") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _is_all_day(start: Any, end: Any) -> bool:
    """True if the event covers whole UTC days.

    The payload has no all-day field, but Chronary stores an all-day event as
    midnight UTC to midnight UTC.
    """
    try:
        first, last = _parse_time(start).astimezone(UTC), _parse_time(end).astimezone(UTC)
    except InvalidPayload:
        return False
    midnight = datetime.min.time()
    return first < last and first.time() == midnight and last.time() == midnight


def parse_reminder(
    payload: bytes,
    headers: Mapping[str, str],
    *,
    secret: str,
    calendar_id: str | None,
) -> ReminderNotice | None:
    """Verify a delivery and return the reminder it carries.

    Raises ``chronary.SignatureVerificationError`` for a missing, stale or
    forged signature and :class:`InvalidPayload` for a signed body we can't
    use. Returns ``None`` for deliveries that are authentic but not for us:
    another event type, or another calendar in the same Chronary org.
    """
    from chronary.webhook import verify_signature

    verify_signature(payload, headers, secret=secret, tolerance=SIGNATURE_TOLERANCE_SECONDS)

    # The v2 signature covers the event type, delivery id and test flag, so
    # these headers are as trustworthy as the body from here on.
    if _header(headers, "X-Chronary-Event-Type") != REMINDER_EVENT_TYPE:
        return None

    try:
        data: Any = json.loads(payload)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise InvalidPayload("body is not JSON") from exc
    if not isinstance(data, dict):
        raise InvalidPayload("body is not a JSON object")

    is_test = _header(headers, "X-Chronary-Test") == "1"
    delivered_calendar = data.get("calendar_id")
    # A test delivery carries placeholder ids, never this calendar's.
    if not is_test and calendar_id and delivered_calendar and delivered_calendar != calendar_id:
        return None

    event_id = data.get("event_id")
    if not isinstance(event_id, str) or not event_id:
        raise InvalidPayload("event_id missing")
    occurrence = data.get("occurrence_start")
    # Chronary documents both as this occurrence's start for a recurring event.
    # Prefer the field that can't mean the series, but don't lose a reminder
    # over an optional one we can't read.
    try:
        start_time = _parse_time(occurrence)
    except InvalidPayload:
        start_time = _parse_time(data.get("start_time"))
    minutes = data.get("reminder_minutes")
    reminder_minutes = (
        minutes if isinstance(minutes, int) and not isinstance(minutes, bool) else None
    )

    # Present and signed: verify_signature rejects a delivery without it.
    delivery_id = _header(headers, "X-Delivery-Id") or ""
    title = data.get("title")
    return ReminderNotice(
        delivery_id=delivery_id,
        event_id=event_id,
        calendar_id=delivered_calendar if isinstance(delivered_calendar, str) else None,
        title=title if isinstance(title, str) and title.strip() else "(untitled)",
        start_time=start_time,
        reminder_minutes=reminder_minutes,
        occurrence_start=occurrence if isinstance(occurrence, str) else None,
        is_test=is_test,
        all_day=_is_all_day(data.get("start_time"), data.get("end_time")),
    )


def _lead_time(minutes: int | None, start: datetime, now: datetime) -> str:
    """Time left until ``start``, e.g. ``"in 10 minutes"``.

    The configured lead time is used only while it is still true (within a
    minute, so a few seconds of delivery delay don't turn "tomorrow" into
    "in 23 hours 59 minutes"); a delivery retried later gets the real figure.
    """
    remaining = max(1, round((start - now).total_seconds() / 60))
    if not minutes or abs(remaining - minutes) > 1:
        minutes = remaining
    if minutes % 1440 == 0:
        days = minutes // 1440
        return "tomorrow" if days == 1 else f"in {days} days"
    hours, rest = divmod(minutes, 60)
    if minutes < 120 and rest:
        return f"in {minutes} minute{'s' if minutes != 1 else ''}"
    phrase = f"in {hours} hour{'s' if hours != 1 else ''}"
    return f"{phrase} {rest} minute{'s' if rest != 1 else ''}" if rest else phrase


def format_reminder(
    notice: ReminderNotice, tz_name: str, *, now: datetime | None = None
) -> tuple[str, str]:
    """Return ``(markdown_v2, plain_text)`` for the reminder message."""
    from .telegram_format import escape_v2

    tz = ZoneInfo(tz_name)
    local = notice.start_time.astimezone(tz)
    current = (now or datetime.now(tz)).astimezone(tz)
    clock = local.strftime("%I:%M %p").lstrip("0")
    when = clock if local.date() == current.date() else f"{local:%a %b} {local.day}, {clock}"
    if notice.is_test and notice.start_time <= current:
        status = "starts now"  # a fixed sample event, whose date is in the past
    elif notice.start_time <= current:
        # Chronary retries for hours after an outage, so this can be late.
        status = "already started"
    else:
        status = f"starts {_lead_time(notice.reminder_minutes, notice.start_time, current)}"
    prefix = "[test] " if notice.is_test else ""

    plain = f"{prefix}⏰ {notice.title} {status} ({when})"
    v2 = (
        f"{escape_v2(prefix)}⏰ *{escape_v2(notice.title)}* {escape_v2(status)} "
        f"\\({escape_v2(when)}\\)"
    )
    return v2, plain


def secret_file_path() -> Path:
    """Where ``sidekick-webhook register`` stores the signing secret (0600)."""
    return paths.config_dir() / "chronary_webhook.secret"


def secret_owner_path() -> Path:
    """Where ``register`` notes which webhook the stored secret belongs to."""
    return paths.config_dir() / "chronary_webhook.id"


def load_webhook_secret() -> str | None:
    """Signing secret: ``CHRONARY_WEBHOOK_SECRET`` env, else the secret file.

    The CLI writes the file instead of printing the secret, so it never lands
    in terminal scrollback or captured logs.
    """
    env_value = os.getenv("CHRONARY_WEBHOOK_SECRET", "").strip()
    if env_value:
        return env_value
    try:
        file_value = secret_file_path().read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return file_value or None


class DeliveryLog:
    """Durable record of processed delivery ids (survives restarts).

    Chronary retries a delivery with the same ``X-Delivery-Id`` until it gets
    a 2xx; recording ids here makes those retries (and restarts in between)
    harmless. Lives in the main SQLite DB on its own connection.
    """

    def __init__(self, db_path: str | None = None, *, conn: sqlite3.Connection | None = None):
        if conn is None:
            path = db_path or paths.db_path()
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(path, check_same_thread=False)
        self._conn = conn
        self._lock = threading.Lock()
        self.last_received_at: datetime | None = None
        with self._lock, self._conn:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS webhook_deliveries ("
                " delivery_id TEXT PRIMARY KEY,"
                " received_at REAL NOT NULL)"
            )

    def record(self, delivery_id: str) -> bool:
        """Record ``delivery_id``; ``True`` if it is new, ``False`` if seen before."""
        now = time.time()
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO webhook_deliveries (delivery_id, received_at) VALUES (?, ?)",
                (delivery_id, now),
            )
            self._conn.execute(
                "DELETE FROM webhook_deliveries WHERE received_at < ?",
                (now - DELIVERY_RETENTION_SECONDS,),
            )
            return cursor.rowcount == 1

    def mark_received(self) -> None:
        self.last_received_at = datetime.now(UTC)
