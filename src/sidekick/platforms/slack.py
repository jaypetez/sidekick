"""Slack adapter.

Concrete `ChatPlatform` using slack-bolt in async + socket mode.
Lives alongside the existing Telegram bot — bot.py launches both
concurrently when SLACK_BOT_TOKEN is set.

Setup (Slack side):
  1. Create a Slack app at https://api.slack.com/apps
  2. Enable Socket Mode → generate an `xapp-…` app-level token
  3. Add Bot Token Scopes: chat:write, app_mentions:read,
     im:history, im:read, im:write
  4. Install to workspace → grab the `xoxb-…` bot user token
  5. Set SLACK_BOT_TOKEN and SLACK_APP_TOKEN in .env

Chat IDs use the prefix "sl:" (so per-chat history and reminder
targets don't collide with Telegram's "tg:" ids).
"""

import asyncio
import functools
import logging
import os
from typing import TYPE_CHECKING, Any

from ..allowlist import DENIED_MESSAGE, is_allowed, parse_str_csv, warn_if_empty
from ..ratelimit import get_default_limiter
from ..util import watch_task
from .base import ChatPlatform, CommandHandler, DefaultHandler, IncomingMessage

if TYPE_CHECKING:
    from slack_bolt.adapter.socket_mode.aiohttp import AsyncSocketModeHandler
    from slack_bolt.app.async_app import AsyncApp

logger = logging.getLogger(__name__)

CHAT_ID_PREFIX = "sl"
SLACK_ALLOWED_USERS_ENV = "SLACK_ALLOWED_USER_IDS"
SLACK_ALLOWED_CHANNELS_ENV = "SLACK_ALLOWED_CHANNELS"

# Message events a person typed: plain, with a file attached, or a thread reply
# that was also sent to the channel. Other subtypes are edits and system notices.
USER_MESSAGE_SUBTYPES = frozenset({None, "file_share", "thread_broadcast"})

NO_TEXT_MESSAGE = (
    "I can only read text, not files or forwarded messages. Please type what you need."
)


def _slack_user_allowlist() -> frozenset[str]:
    return parse_str_csv(os.getenv(SLACK_ALLOWED_USERS_ENV))


def _slack_channel_allowlist() -> frozenset[str]:
    return parse_str_csv(os.getenv(SLACK_ALLOWED_CHANNELS_ENV))


class SlackPlatform(ChatPlatform):
    name = "slack"

    def __init__(
        self,
        *,
        bot_token: str | None = None,
        app_token: str | None = None,
    ) -> None:
        self._bot_token = bot_token or os.environ["SLACK_BOT_TOKEN"]
        self._app_token = app_token or os.environ["SLACK_APP_TOKEN"]
        self._commands: dict[str, CommandHandler] = {}
        self._default_handler: DefaultHandler | None = None
        self._app: AsyncApp | None = None
        self._socket_handler: AsyncSocketModeHandler | None = None
        self._app_task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------
    # ChatPlatform interface
    # ------------------------------------------------------------------

    async def start(self) -> None:
        # Imported lazily so the dependency is only required when Slack
        # is actually enabled.
        from slack_bolt.adapter.socket_mode.aiohttp import AsyncSocketModeHandler
        from slack_bolt.app.async_app import AsyncApp

        self._app = AsyncApp(token=self._bot_token)
        warn_if_empty(_slack_user_allowlist(), SLACK_ALLOWED_USERS_ENV)
        self._register_listeners(self._app)
        self._socket_handler = AsyncSocketModeHandler(self._app, self._app_token)
        # start_async() returns a coroutine that runs forever — run as a task
        self._app_task = watch_task(
            asyncio.create_task(self._socket_handler.start_async()),  # type: ignore[no-untyped-call]
            "slack-socket-mode",
        )
        logger.info("Slack platform started (socket mode)")

    @property
    def is_running(self) -> bool:
        """True while the socket-mode connection task is alive."""
        return self._app_task is not None and not self._app_task.done()

    @property
    def is_connected(self) -> bool:
        """True while there is an open connection to Slack.

        The task outlives the connection: with a bad token, or after a lost
        connection, the library keeps trying inside it.
        """
        client = getattr(self._socket_handler, "client", None)
        session = getattr(client, "current_session", None)
        return self.is_running and session is not None and not session.closed

    async def stop(self) -> None:
        if self._socket_handler is not None:
            await self._socket_handler.close_async()  # type: ignore[no-untyped-call]
        if self._app_task is not None and not self._app_task.done():
            self._app_task.cancel()
        logger.info("Slack platform stopped")

    async def send_message(
        self,
        chat_id: str,
        text: str,
        *,
        markdown: bool = True,
    ) -> None:
        channel = _strip_prefix(chat_id)
        if self._app is None:
            raise RuntimeError("SlackPlatform.send_message called before start()")
        await self._app.client.chat_postMessage(
            channel=channel,
            text=_escape(text),
            mrkdwn=markdown,
        )

    def register_command(self, name: str, handler: CommandHandler) -> None:
        self._commands[name] = handler

    def register_default_handler(self, handler: DefaultHandler) -> None:
        self._default_handler = handler

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _register_listeners(self, app: "AsyncApp") -> None:
        @app.event("message")
        async def _on_message(event: dict[str, Any], say: Any) -> None:
            # Ignore bot's own messages, edits, and channel join/leave events.
            if event.get("subtype") not in USER_MESSAGE_SUBTYPES:
                return
            if event.get("bot_id"):
                return

            text = _unescape(event.get("text") or "").strip()
            channel = event.get("channel", "")
            user = event.get("user", "")
            chat_id = f"{CHAT_ID_PREFIX}:{channel}"
            # Answer in the thread the message was posted in, if any.
            if event.get("thread_ts"):
                say = functools.partial(say, thread_ts=event["thread_ts"])

            # Optional channel allowlist — if set, only those channels. Checked
            # before the user so the bot stays silent everywhere else, instead of
            # posting the denial reply in a channel it should ignore.
            channel_allow = _slack_channel_allowlist()
            if channel_allow and not is_allowed(channel, channel_allow):
                logger.warning(
                    "slack_denied reason=channel_not_allowlisted user_id=%s channel=%s",
                    user,
                    channel,
                )
                return

            # Closed-by-default user allowlist.
            user_allow = _slack_user_allowlist()
            if not is_allowed(user, user_allow):
                logger.warning(
                    "slack_denied reason=not_allowlisted user_id=%s channel=%s",
                    user,
                    channel,
                )
                await say(text=DENIED_MESSAGE, mrkdwn=False)
                return

            # Per-user rate limit.
            limiter = get_default_limiter()
            if not await limiter.acquire(("sl", user)):
                logger.warning("slack_rate_limited user_id=%s channel=%s", user, channel)
                await say(
                    text="You're sending messages too quickly — please slow down and try again.",
                    mrkdwn=False,
                )
                return

            # A file without a caption, or a forward without a comment. An empty
            # turn must not reach the LLM, which can reject it.
            if not text:
                await say(text=NO_TEXT_MESSAGE, mrkdwn=False)
                return

            # Command handling: messages starting with `/`
            if text.startswith("/"):
                parts = text.split(None, 1)
                cmd_name = parts[0].lstrip("/").lower()
                args = parts[1].split() if len(parts) > 1 else []
                handler = self._commands.get(cmd_name)
                if handler:
                    msg = IncomingMessage(
                        chat_id=chat_id, sender_id=user, text=text, platform=self.name
                    )
                    reply = await handler(msg, args)
                    if reply:
                        await say(text=_escape(reply), mrkdwn=True)
                    return

            if self._default_handler is None:
                return

            msg = IncomingMessage(chat_id=chat_id, sender_id=user, text=text, platform=self.name)
            try:
                reply = await self._default_handler(msg)
            except Exception:
                logger.exception("Slack default handler raised for chat %s", chat_id)
                reply = "Sorry, something went wrong. Please try again."
            if reply:
                await say(text=_escape(reply), mrkdwn=True)


def _unescape(text: str) -> str:
    """Decode the three characters Slack escapes in message text.

    Only ``&``, ``<`` and ``>`` are escaped, so ``html.unescape`` would decode
    too much. ``&amp;`` goes last: a typed "&lt;" arrives as ``&amp;lt;`` and
    must be decoded once, not twice.
    """
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def _escape(text: str) -> str:
    """Escape outgoing text, so a reply can't ping anyone.

    Replies can repeat what someone typed or stored, and a raw ``<!channel>``
    or ``<@U123>`` in them is a live mention. Formatting such as ``*bold*`` is
    unaffected, but ``<url|label>`` links show as typed.
    """
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _strip_prefix(chat_id: str) -> str:
    """Convert "sl:C0123" back to the raw Slack channel id."""
    if chat_id.startswith(f"{CHAT_ID_PREFIX}:"):
        return chat_id.split(":", 1)[1]
    return chat_id
