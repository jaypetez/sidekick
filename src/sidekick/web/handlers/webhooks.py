"""``POST /webhooks/chronary`` — receive Chronary ``event.reminder`` pushes.

Exempt from session/bearer auth, CSRF and the Host check (see
``web/auth.py::WEBHOOK_PATHS``); authenticity comes from the HMAC
signature, verified here before anything else is trusted. The route
answers 404 unless a signing secret is configured (``CHRONARY_WEBHOOK_SECRET``
or the file ``sidekick-webhook register`` writes), so it simply
doesn't exist on installs that haven't opted in.

Delivery to Telegram happens in a background task so we can acknowledge
inside Chronary's 10-second window regardless of Telegram latency. The
delivery id is recorded *before* acknowledging, so a Chronary retry of the
same delivery is a no-op even across a restart. That also means Chronary
won't resend it, so the task itself retries temporary Telegram errors.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import UTC, datetime, timedelta
from typing import Any

from aiohttp import web
from chronary import SignatureVerificationError
from telegram.error import BadRequest, NetworkError, RetryAfter

from ... import runtime_config
from ...reminders import pre_event_paused
from ...telegram_format import send_markdown_v2
from ...util import run_sync, watch_task
from ...webhooks import (
    MAX_BODY_BYTES,
    DeliveryLog,
    InvalidPayload,
    ReminderNotice,
    format_reminder,
    load_webhook_secret,
    parse_reminder,
)

logger = logging.getLogger(__name__)

WEBHOOK_LOG_KEY = "webhook_log"
WEBHOOK_TASKS_KEY = "webhook_tasks"

# A failed Telegram send is retried after 2 s, doubling up to a minute, for
# this long at most and never past the start of the event.
RETRY_FIRST_DELAY_SECONDS = 2.0
RETRY_MAX_DELAY_SECONDS = 60.0
RETRY_WINDOW_SECONDS = 15 * 60


def _delivery_log(app: web.Application) -> DeliveryLog:
    log = app.get(WEBHOOK_LOG_KEY)
    if log is None:
        log = DeliveryLog()
        app[WEBHOOK_LOG_KEY] = log
    assert isinstance(log, DeliveryLog)
    return log


async def chronary(request: web.Request) -> web.StreamResponse:
    secret = load_webhook_secret()
    if not secret:
        raise web.HTTPNotFound()

    if request.content_length is not None and request.content_length > MAX_BODY_BYTES:
        raise web.HTTPRequestEntityTooLarge(
            max_size=MAX_BODY_BYTES, actual_size=request.content_length
        )
    # Read to EOF: a single read(n) returns only what has arrived so far, and a
    # body split across packets would then fail its signature check.
    body = bytearray()
    async for chunk in request.content.iter_any():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_BODY_BYTES, actual_size=len(body))

    try:
        notice = parse_reminder(
            bytes(body),
            request.headers,
            secret=secret,
            calendar_id=os.getenv("CHRONARY_CALENDAR_ID") or None,
        )
    except SignatureVerificationError as exc:
        # Never log the body or headers of an unauthenticated request.
        logger.warning("Rejected Chronary webhook from %s: %s", request.remote, exc)
        raise web.HTTPUnauthorized(reason="invalid signature") from exc
    except InvalidPayload as exc:
        logger.warning("Unusable Chronary webhook payload: %s", exc)
        raise web.HTTPBadRequest(reason="invalid payload") from exc

    log = _delivery_log(request.app)
    log.mark_received()
    if notice is None:
        return web.Response(status=204)  # authentic, but not a reminder for us

    lead_time = runtime_config.get_int("PRE_EVENT_REMINDER_MINUTES", 30) or 0
    if lead_time <= 0 and not notice.is_test:
        # Chronary keeps pushing (its calendar default is separate), so the
        # "0 turns reminders off" setting has to be enforced here. Test
        # deliveries still go through: `sidekick-webhook test` reports success.
        logger.info("Chronary delivery %s ignored: pre-event reminders off", notice.delivery_id)
        return web.json_response({"status": "disabled"})

    if runtime_config.pre_event_source() != "webhook" and not notice.is_test:
        # The 5-minute check announces events now; this would be a second alert.
        logger.info("Chronary delivery %s ignored: the source is polling", notice.delivery_id)
        return web.json_response({"status": "disabled"})

    if notice.all_day and not notice.is_test:
        # Its start is midnight UTC, which is some other time here, and "starts in
        # 30 minutes" means nothing for a birthday. Polling skips these too.
        logger.info("Chronary delivery %s ignored: all-day event", notice.delivery_id)
        return web.json_response({"status": "all_day"})

    if not await run_sync(log.record, notice.delivery_id):
        logger.info("Duplicate Chronary delivery %s ignored", notice.delivery_id)
        return web.json_response({"status": "duplicate"})

    task = watch_task(
        asyncio.create_task(_deliver(request.app["bot_data"], notice)),
        f"webhook-delivery:{notice.delivery_id}",
    )
    tasks: set[asyncio.Task[Any]] = request.app.setdefault(WEBHOOK_TASKS_KEY, set())
    tasks.add(task)  # keep a reference until it finishes
    task.add_done_callback(tasks.discard)
    return web.json_response({"status": "accepted"})


async def _deliver(bot_data: dict[str, Any], notice: ReminderNotice) -> None:
    agent = bot_data.get("agent")
    bot = getattr(agent, "bot", None)
    chat_id = os.getenv("REMINDER_CHAT_ID", "").strip()
    if bot is None or not chat_id:
        logger.warning(
            "Chronary reminder for event %s not delivered: %s",
            notice.event_id,
            "no Telegram bot (web-only mode)" if bot is None else "REMINDER_CHAT_ID unset",
        )
        return
    deadline = min(notice.start_time, datetime.now(UTC) + timedelta(seconds=RETRY_WINDOW_SECONDS))
    delay = RETRY_FIRST_DELAY_SECONDS
    while True:
        # Checked before every attempt: alerts can be turned off while a retry
        # waits. `sidekick-webhook test` must arrive either way.
        lead_time = runtime_config.get_int("PRE_EVENT_REMINDER_MINUTES", 30) or 0
        off = pre_event_paused() or lead_time <= 0 or runtime_config.pre_event_source() != "webhook"
        if off and not notice.is_test:
            logger.info("Pre-event reminders are off; event %s not announced", notice.event_id)
            return
        # Formatted on every attempt: the wording can depend on the time.
        v2, plain = format_reminder(notice, runtime_config.timezone_name())
        try:
            await send_markdown_v2(bot, int(chat_id), v2, plain_text=plain)
            break
        except BadRequest:
            raise  # a NetworkError subclass, but resending won't help
        except (NetworkError, RetryAfter) as exc:
            wait = delay
            if isinstance(exc, RetryAfter):
                wait = max(wait, _retry_after_seconds(exc))
            if datetime.now(UTC) + timedelta(seconds=wait) >= deadline:
                logger.error("Giving up on reminder for event %s: %s", notice.event_id, exc)
                return
            logger.warning(
                "Reminder for event %s not sent (%s); retrying in %.0f s",
                notice.event_id,
                exc,
                wait,
            )
        await asyncio.sleep(wait)
        delay = min(delay * 2, RETRY_MAX_DELAY_SECONDS)
    logger.info("Delivered Chronary reminder for event %s", notice.event_id)


def _retry_after_seconds(exc: RetryAfter) -> float:
    """PTB returns seconds, or a timedelta (opt-in now, the default later)."""
    value = exc.retry_after
    return value.total_seconds() if isinstance(value, timedelta) else float(value)


async def cancel_deliveries(app: web.Application) -> None:
    """App cleanup: don't leave a retry sleeping past the end of the loop."""
    tasks = list(app.get(WEBHOOK_TASKS_KEY) or ())
    if not tasks:
        return
    logger.warning("Shutting down with %d reminder(s) not delivered", len(tasks))
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
