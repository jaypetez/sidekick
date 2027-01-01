"""Tests for the MarkdownV2 escape helpers."""

from __future__ import annotations

import re
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.constants import ParseMode
from telegram.error import BadRequest, NetworkError, RetryAfter, TimedOut

from sidekick.telegram_format import escape_v2, reply_safe, send_safe, split_message


def test_escape_v2_escapes_all_special_chars():
    # MarkdownV2 special chars per Telegram spec.
    specials = r"_*[]()~`>#+-=|{}.!"
    escaped = escape_v2(specials)
    for ch in specials:
        assert f"\\{ch}" in escaped


def test_escape_v2_plain_text_unchanged():
    assert escape_v2("hello world") == "hello world"


def test_escape_v2_period_and_dash():
    out = escape_v2("hi. - ok")
    assert "\\." in out
    assert "\\-" in out


@pytest.mark.asyncio
async def test_send_safe_uses_markdown_v2_on_success():
    bot = MagicMock()
    bot.send_message = AsyncMock(return_value="msg")
    result = await send_safe(bot, 42, "hello.")
    bot.send_message.assert_awaited_once()
    kwargs = bot.send_message.await_args.kwargs
    assert kwargs["parse_mode"] == ParseMode.MARKDOWN_V2
    assert kwargs["chat_id"] == 42
    assert "\\." in kwargs["text"]
    assert result == "msg"


@pytest.mark.asyncio
async def test_send_safe_falls_back_to_plain_text_on_bad_request():
    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=[BadRequest("can't parse entities"), "plain-msg"])
    result = await send_safe(bot, 7, "tricky [text]")
    assert bot.send_message.await_count == 2
    second_kwargs = bot.send_message.await_args_list[1].kwargs
    # Fallback must be the original unescaped text and must not request MarkdownV2.
    assert second_kwargs["text"] == "tricky [text]"
    assert "parse_mode" not in second_kwargs
    assert result == "plain-msg"


@pytest.mark.asyncio
async def test_reply_safe_uses_markdown_v2_on_success():
    message = MagicMock()
    message.reply_text = AsyncMock(return_value="ok")
    result = await reply_safe(message, "hi!")
    message.reply_text.assert_awaited_once()
    kwargs = message.reply_text.await_args.kwargs
    assert kwargs["parse_mode"] == ParseMode.MARKDOWN_V2
    assert "\\!" in kwargs["text"]
    assert result == "ok"


@pytest.mark.asyncio
async def test_reply_safe_falls_back_on_bad_request():
    message = MagicMock()
    message.reply_text = AsyncMock(side_effect=[BadRequest("entity"), "plain-reply"])
    result = await reply_safe(message, "raw _text_")
    assert message.reply_text.await_count == 2
    second_kwargs = message.reply_text.await_args_list[1].kwargs
    assert second_kwargs["text"] == "raw _text_"
    assert "parse_mode" not in second_kwargs
    assert result == "plain-reply"


@pytest.fixture
def no_waiting(monkeypatch):
    waits = AsyncMock()
    monkeypatch.setattr("sidekick.telegram_format.asyncio.sleep", waits)
    return waits


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "wait"), [(TimedOut(), 1), (NetworkError("down"), 1), (RetryAfter(7), 7)]
)
async def test_reply_safe_retries_temporary_errors(no_waiting, error, wait):
    message = MagicMock()
    message.reply_text = AsyncMock(side_effect=[error, "ok"])
    assert await reply_safe(message, "Deleted.") == "ok"
    no_waiting.assert_awaited_once_with(wait)


@pytest.mark.asyncio
async def test_reply_safe_gives_up_in_the_end(no_waiting):
    message = MagicMock()
    message.reply_text = AsyncMock(side_effect=NetworkError("down"))
    with pytest.raises(NetworkError):
        await reply_safe(message, "Deleted.")
    assert message.reply_text.await_count == 4

    message.reply_text = AsyncMock(side_effect=RetryAfter(3600))
    with pytest.raises(RetryAfter):
        await reply_safe(message, "Deleted.")
    assert message.reply_text.await_count == 1


# --- Long messages ----------------------------------------------------------


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _fake_telegram(*, reject_markdown_containing: str | None = None):
    """A send function that enforces Telegram's limit; returns (send, delivered).

    Like the real API, the limit applies to the text after entity parsing.
    """
    delivered: list[str] = []

    async def send(*, text, parse_mode=None, **kwargs):
        if parse_mode is not None:
            # An escape cut in half would leave a dangling backslash.
            assert not re.search(r"(?<!\\)(\\\\)*\\$", text)
            text = re.sub(r"\\(.)", r"\1", text)
            if reject_markdown_containing and reject_markdown_containing in text:
                raise BadRequest("Can't parse entities")
        if _utf16_len(text) > 4096:
            raise BadRequest("Message is too long")
        if not text.strip():
            raise BadRequest("Message text is empty")
        delivered.append(text)
        return f"msg-{len(delivered)}"

    return send, delivered


@pytest.mark.parametrize("text", ["", "short", "x" * 4096, "\n\n padded \n" * 3])
def test_split_message_leaves_text_within_the_limit_alone(text):
    assert split_message(text) == [text]


def test_split_message_prefers_paragraph_then_line_then_word():
    assert split_message("aaaa bb\n\ncc\ndd ee", limit=14) == ["aaaa bb", "cc\ndd ee"]
    assert split_message("aaaa bb\ncc dd ee", limit=12) == ["aaaa bb", "cc dd ee"]
    assert split_message("aaaa bbbb cccc", limit=10) == ["aaaa bbbb", "cccc"]
    # A boundary right at the limit is used, so the part is exactly full.
    assert split_message("aaaa bbbb", limit=4) == ["aaaa", "bbbb"]


def test_split_message_ignores_a_boundary_that_leaves_a_tiny_part():
    assert split_message("a\n\n" + "b" * 17, limit=10) == ["a\n\n" + "b" * 7, "b" * 10]


def test_split_message_keeps_indentation_of_the_next_line():
    assert split_message("aaaaaaa\n  - bb", limit=10) == ["aaaaaaa", "  - bb"]


def test_split_message_counts_utf16_units():
    parts = split_message("\U0001f600" * 3000)
    assert "".join(parts) == "\U0001f600" * 3000
    assert [_utf16_len(p) for p in parts] == [4096, 1904]


def test_split_message_drops_blank_parts():
    assert split_message("aaaa" + " " * 30 + "bbbb", limit=10)[0].strip() == "aaaa"
    assert all(p.strip() for p in split_message("aaaa" + " " * 30 + "bbbb", limit=10))


@pytest.mark.parametrize("length", [4097, 8192, 20000])
@pytest.mark.asyncio
async def test_reply_safe_delivers_long_text_in_order(length):
    send, delivered = _fake_telegram()
    message = MagicMock()
    message.reply_text = send
    # Every character needs escaping, so the escaped text is twice as long.
    result = await reply_safe(message, "." * length)
    assert "".join(delivered) == "." * length
    assert result == f"msg-{len(delivered)}"


@pytest.mark.asyncio
async def test_send_safe_delivers_long_text():
    send, delivered = _fake_telegram()
    bot = MagicMock()
    bot.send_message = send
    words = " ".join(f"word-{i}." for i in range(1500))
    await send_safe(bot, 42, words)
    assert len(delivered) > 1
    assert " ".join(delivered) == words


@pytest.mark.asyncio
async def test_plain_text_fallback_applies_to_the_rejected_part_only():
    send, delivered = _fake_telegram(reject_markdown_containing="BAD")
    message = MagicMock()
    message.reply_text = AsyncMock(side_effect=send)
    first, second = "a." * 1500, "BAD." * 900
    await reply_safe(message, f"{first}\n\n{second}")
    assert delivered == [first, second]
    modes = [c.kwargs.get("parse_mode") for c in message.reply_text.await_args_list]
    assert modes == [ParseMode.MARKDOWN_V2, ParseMode.MARKDOWN_V2, None]
