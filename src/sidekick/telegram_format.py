"""Telegram MarkdownV2 helpers.

Telegram's MarkdownV2 requires escaping a specific set of characters
even outside formatting runs. The LLM produces free-form text that
routinely contains unescaped ``.``, ``-``, ``(`` etc., which makes
``parse_mode=MarkdownV2`` reject the whole message with ``BadRequest:
can't parse entities``.

Strategy: flat-escape every outbound message and try MarkdownV2. If
Telegram still rejects it (rare — usually unmatched code fences from
the LLM), retry as plain text. The user always sees *something*.

Text over Telegram's message limit is split first, and each part gets its
own escape and fallback, so a split can never land inside an escape.

Refining the escape to leave legitimate fenced code blocks intact is a
wishlist follow-up.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import timedelta
from functools import partial
from typing import TYPE_CHECKING, Any

from telegram.constants import MessageLimit, ParseMode
from telegram.error import BadRequest, NetworkError, RetryAfter
from telegram.helpers import escape_markdown

if TYPE_CHECKING:
    from telegram import Bot, Message

logger = logging.getLogger(__name__)


def escape_v2(text: str) -> str:
    """Escape ``text`` for Telegram MarkdownV2.

    Thin wrapper around :func:`telegram.helpers.escape_markdown` pinned
    to version 2 so callers don't have to remember the kwarg.
    """
    return escape_markdown(text, version=2)


def split_message(text: str, limit: int = MessageLimit.MAX_TEXT_LENGTH) -> list[str]:
    """Split plain ``text`` into parts Telegram accepts as single messages.

    Breaks at the last paragraph, line or word boundary in the second half of
    each part, and mid-word only when there is none. Length is counted in
    UTF-16 code units (how Telegram measures entities), which is never less
    than the number of characters. The limit applies after entity parsing, so
    escaping the parts afterwards doesn't push them over it.
    """
    parts: list[str] = []
    while True:
        end = units = 0
        for ch in text:
            units += 2 if ch > "\uffff" else 1
            if units > limit:
                break
            end += 1
        if end == len(text):
            break
        for sep in ("\n\n", "\n", " "):
            cut = text.rfind(sep, end // 2, end + len(sep))
            if cut > 0:
                break
        else:
            cut, sep = end, ""
        parts.append(text[:cut])
        text = text[cut + len(sep) :]
    parts.append(text)
    # Telegram rejects blank messages.
    return [part for part in parts if part.strip()] or [text]


async def send_safe(
    bot: Bot, chat_id: int, text: str, *, retry_delays: Sequence[float] = (), **kwargs: Any
) -> Message:
    """Send ``text`` as MarkdownV2 with a plain-text fallback.

    Long text goes out as several messages; returns the last resulting
    :class:`telegram.Message`. ``kwargs`` are forwarded to
    :meth:`Bot.send_message` (e.g. ``disable_notification``). See
    :func:`_with_retry` for ``retry_delays``.
    """
    for part in split_message(text):
        send = partial(send_markdown_v2, bot, chat_id, escape_v2(part), plain_text=part, **kwargs)
        sent = await _with_retry(send, retry_delays)
    return sent


async def send_plain(
    bot: Bot, chat_id: int, text: str, *, retry_delays: Sequence[float] = ()
) -> None:
    """Send ``text`` unformatted, as several messages if it is long."""
    for part in split_message(text):
        await _with_retry(partial(bot.send_message, chat_id=chat_id, text=part), retry_delays)


async def send_markdown_v2(
    bot: Bot, chat_id: int, text_v2: str, *, plain_text: str, **kwargs: Any
) -> Message:
    """Send pre-formatted MarkdownV2, falling back to ``plain_text``.

    For messages whose formatting we build ourselves (e.g. a bold event
    title): the caller escapes the dynamic parts with :func:`escape_v2` and
    keeps its own ``*bold*`` markers. If Telegram still rejects the entities,
    ``plain_text`` is sent instead so the user always gets the message.
    """
    try:
        return await bot.send_message(
            chat_id=chat_id, text=text_v2, parse_mode=ParseMode.MARKDOWN_V2, **kwargs
        )
    except BadRequest:
        logger.warning("Telegram rejected MarkdownV2 message; resending as plain text")
        return await bot.send_message(chat_id=chat_id, text=plain_text, **kwargs)


# Waits between attempts to send a reply.
REPLY_RETRY_DELAYS_SECONDS = (1.0, 3.0, 10.0)
# Telegram can ask for a longer pause than it is worth waiting.
MAX_RETRY_AFTER_SECONDS = 60.0


async def _with_retry(send: Callable[[], Awaitable[Message]], delays: Sequence[float]) -> Message:
    """``send()``, repeated after temporary errors with these waits in between.

    After a timeout Telegram may already have delivered the message, so this can
    send it twice. That is better than an action without any confirmation, or a
    reminder that never arrives.
    """
    for delay in delays:
        try:
            return await send()
        except BadRequest:
            raise  # a NetworkError subclass, but resending won't help
        except RetryAfter as exc:
            after = exc.retry_after
            seconds = after.total_seconds() if isinstance(after, timedelta) else float(after)
            if seconds > MAX_RETRY_AFTER_SECONDS:
                raise
            delay = max(delay, seconds)
            logger.warning("Telegram asked to wait %.0f s before sending a message", delay)
        except NetworkError as exc:
            logger.warning("Message not sent (%s); retrying in %.0f s", exc, delay)
        await asyncio.sleep(delay)
    return await send()


async def reply_safe(message: Message, text: str, **kwargs: Any) -> Message:
    """Reply to ``message`` using MarkdownV2, falling back to plain text.

    Long text goes out as several replies; returns the last one. Temporary
    Telegram errors are retried.
    """
    for part in split_message(text):
        try:
            send = partial(
                message.reply_text,
                text=escape_v2(part),
                parse_mode=ParseMode.MARKDOWN_V2,
                **kwargs,
            )
            sent = await _with_retry(send, REPLY_RETRY_DELAYS_SECONDS)
        except BadRequest:
            logger.warning("Telegram rejected MarkdownV2 reply; resending as plain text")
            send = partial(message.reply_text, text=part, **kwargs)
            sent = await _with_retry(send, REPLY_RETRY_DELAYS_SECONDS)
    return sent
