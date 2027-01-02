"""
Sidekick — chat bot with optional Telegram + Slack + always-on web UI.

Entry point. Wires together:
  - Telegram bot (python-telegram-bot v21), optional — only when
    ``TELEGRAM_BOT_TOKEN`` is set
  - Slack adapter (optional), enabled when both Slack tokens are set
  - In-process aiohttp web dashboard + chat UI (default on)
  - mcp_server.py (subprocess MCP server for calendar + tasks)
  - SidekickAgent (Claude / Ollama tool-use loop)
  - APScheduler (morning summary + pre-event reminders, Telegram-only)

When ``TELEGRAM_BOT_TOKEN`` is blank/missing, the bot starts in
"web-only" mode — no Telegram polling, web UI becomes the only chat
surface (open ``http://127.0.0.1:8080/chat``).

Run:
    python -m sidekick.bot     # or: sidekick
"""

import asyncio
import contextlib
import logging
import os
import signal
import sys
from collections.abc import Coroutine
from datetime import UTC, datetime
from typing import Any, TypeAlias, TypeVar

import anyio
from dotenv import load_dotenv
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.message import SessionMessage
from telegram import Bot, Update
from telegram.constants import ChatAction
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    Defaults,
    MessageHandler,
    filters,
)

load_dotenv()

from . import __version__, announce, runtime_config  # noqa: E402
from .agent import PERSONALITY_PRESETS, SidekickAgent  # noqa: E402
from .allowlist import (  # noqa: E402
    DENIED_MESSAGE,
    is_allowed,
    parse_int_csv,
    warn_if_empty,
)
from .llm import (  # noqa: E402
    LLMClient,
    LLMConfigError,
    LLMUnavailableError,
    UnavailableClient,
    build_llm_client,
)
from .logging_setup import (  # noqa: E402
    install_redacting_excepthook,
    install_redaction_filter,
)
from .mcp_client import McpConnection  # noqa: E402
from .platforms.base import IncomingMessage  # noqa: E402
from .ratelimit import get_default_limiter  # noqa: E402
from .reminders import load_custom_reminders, setup_scheduler  # noqa: E402
from .telegram_format import reply_safe  # noqa: E402
from .util import slack_configured, watch_task, web_bind  # noqa: E402
from .web import make_app as make_web_app  # noqa: E402

T = TypeVar("T")

TELEGRAM_ALLOWED_ENV = "TELEGRAM_ALLOWED_USER_IDS"

MCP_STARTUP_TIMEOUT_SECONDS = 15.0
# Delay before restarting a dead MCP subprocess. Doubles on each failure, and
# starts over once a subprocess has stayed up for MCP_STABLE_SECONDS.
MCP_RESTART_DELAY_SECONDS = 1.0
MCP_RESTART_MAX_DELAY_SECONDS = 60.0
MCP_STABLE_SECONDS = 60.0


def _telegram_allowlist() -> frozenset[int]:
    """Re-read the allowlist on each call so tests can monkeypatch the env."""
    return parse_int_csv(os.getenv(TELEGRAM_ALLOWED_ENV))


def _deny(update: Update, *, reason: str) -> None:
    user = update.effective_user
    chat = update.effective_chat
    logger.warning(
        "telegram_denied reason=%s user_id=%s username=%s chat_id=%s",
        reason,
        getattr(user, "id", None),
        getattr(user, "username", None),
        getattr(chat, "id", None),
    )


# python-telegram-bot's Application is generic over (bot, context, user_data,
# chat_data, bot_data, job_queue). We don't customize any of them — alias to Any
# everywhere so we don't have to repeat the full parameter list per usage.
AppT: TypeAlias = Application[Any, Any, Any, Any, Any, Any]

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s — %(message)s",
    level=logging.INFO,
)
# httpx logs every request URL at INFO, and python-telegram-bot's URLs embed
# the bot token (https://api.telegram.org/bot<TOKEN>/getUpdates) — that would
# put the token in the log on every long-poll. Keep httpx at WARNING; the
# redaction filter below is the second line of defense.
logging.getLogger("httpx").setLevel(logging.WARNING)
install_redaction_filter()
logger = logging.getLogger(__name__)


# Environment variables propagated to the MCP subprocess. The subprocess
# only talks to Chronary + SQLite — it does not call the LLM, the chat
# platforms, or the web dashboard, so secrets for those services are
# deliberately withheld. Process-runtime vars (PATH, locale, HOME) stay
# because the interpreter itself needs them.
_MCP_ENV_ALLOWLIST: frozenset[str] = frozenset(
    {
        # process runtime
        "PATH",
        "PYTHONUNBUFFERED",
        "PYTHONIOENCODING",
        "LANG",
        "LC_ALL",
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "TEMP",
        "TMP",
        # network: reach Chronary the same way the main process does (httpx
        # reads both spellings of the proxy variables)
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        # app-specific (Chronary + SQLite + timezone + paths)
        "CHRONARY_API_KEY",
        "CHRONARY_AGENT_ID",
        "CHRONARY_CALENDAR_ID",
        "TIMEZONE",
        "SIDEKICK_DB_PATH",
        "SIDEKICK_CONFIG_DIR",
        "SIDEKICK_RUNTIME_CONFIG",
        "SIDEKICK_MEMORY_MAX",
    }
)


def _build_mcp_env() -> dict[str, str]:
    """Return a scoped env dict for the MCP subprocess.

    Filters out unrelated secrets (TELEGRAM_BOT_TOKEN, SLACK_*_TOKEN,
    ANTHROPIC_API_KEY, SIDEKICK_WEB_AUTH_TOKEN, ...) so a compromise of
    the MCP subprocess cannot exfiltrate them.
    """
    env = {k: v for k, v in os.environ.items() if k in _MCP_ENV_ALLOWLIST}
    # The settings page can override TIMEZONE in runtime.json; hand the
    # subprocess the effective value so calendar day boundaries match.
    env["TIMEZONE"] = runtime_config.timezone_name()
    return env


# ---------------------------------------------------------------------------
# Telegram handlers
# ---------------------------------------------------------------------------


async def _require_allowed(update: Update) -> bool:
    """Gate a command handler on the Telegram allowlist.

    Returns ``True`` when the handler may proceed. Updates without a
    message (e.g. an *edited* ``/reset``) are ignored rather than tripping
    an assert. Every command goes through here — ``/personality`` in
    particular rewrites the system prompt for all chats, so it must never
    be reachable by a stranger who finds the bot.
    """
    if update.message is None or update.effective_chat is None:
        return False
    user = update.effective_user
    if not is_allowed(getattr(user, "id", None), _telegram_allowlist()):
        _deny(update, reason="not_allowlisted")
        await update.message.reply_text(DENIED_MESSAGE)
        return False
    return True


async def handle_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_allowed(update):
        return
    assert update.message is not None
    await update.message.reply_text(
        "Hi! I'm Sidekick, your personal assistant.\n\n"
        "Just talk to me naturally — try things like:\n"
        '• "What\'s on the calendar this week?"\n'
        '• "Add soccer practice tomorrow at 4:30pm"\n'
        '• "Move Tuesday\'s dentist to Thursday at 2pm"\n'
        '• "Delete the PTA meeting on Friday"\n\n'
        "Use /reset to clear our conversation history.\n"
        "Use /get_id to see this chat's ID (useful for setting up reminders).\n"
        "Use /version to see which Sidekick version is running.\n"
        "Use /personality to change my tone (try: snarky, pirate, formal, butler)."
    )


async def handle_reset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_allowed(update):
        return
    assert update.effective_chat is not None and update.message is not None
    agent: SidekickAgent = context.bot_data["agent"]
    agent.clear_history(update.effective_chat.id)
    await update.message.reply_text("Conversation history cleared!")


async def handle_get_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_allowed(update):
        return
    assert update.effective_chat is not None and update.message is not None
    chat_id = update.effective_chat.id
    await update.message.reply_text(
        f"This chat's ID is: {chat_id}\n\n"
        f"Set REMINDER_CHAT_ID={chat_id} in your .env file to enable "
        "morning summaries and pre-event reminders here."
    )


async def handle_version(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_allowed(update):
        return
    assert update.message is not None
    await update.message.reply_text(f"Sidekick {__version__}")


async def handle_personality(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _require_allowed(update):
        return
    assert update.message is not None
    agent: SidekickAgent = context.bot_data["agent"]
    args = " ".join(context.args) if context.args else ""

    if not args:
        current = agent.personality or "default (friendly assistant)"
        presets = ", ".join(k for k in PERSONALITY_PRESETS if k != "default")
        await update.message.reply_text(
            f"Current personality: {current}\n\n"
            f"Usage: /personality <style>\n"
            f"Presets: {presets}\n"
            f"Or use any freeform description."
        )
        return

    label = agent.set_personality(args)
    await update.message.reply_text(f"Personality set to: {label}")


def _start_turn(bot_data: dict[str, Any], work: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
    """Run ``work`` as a task that shutdown cancels (see ``SidekickApplication.stop``)."""
    task = asyncio.create_task(work)
    turns: set[asyncio.Task[Any]] = bot_data.setdefault(TELEGRAM_TURNS_KEY, set())
    turns.add(task)
    task.add_done_callback(turns.discard)
    return task


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text or not update.effective_chat:
        return

    user = update.effective_user
    if not is_allowed(getattr(user, "id", None), _telegram_allowlist()):
        _deny(update, reason="not_allowlisted")
        await update.message.reply_text(DENIED_MESSAGE)
        return

    chat_id = update.effective_chat.id
    user_text = update.message.text
    agent: SidekickAgent = context.bot_data["agent"]

    limiter = get_default_limiter()
    if not await limiter.acquire(("tg", getattr(user, "id", chat_id))):
        logger.warning(
            "telegram_rate_limited user_id=%s chat_id=%s",
            getattr(user, "id", None),
            chat_id,
        )
        await update.message.reply_text(
            "You're sending messages too quickly — please slow down and try again."
        )
        return

    # Started before the first network call: updates are handled concurrently, and
    # two quick messages must reach the agent's per-chat queue in the order sent.
    turn = _start_turn(context.bot_data, agent.process_message(chat_id, user_text))

    # Best-effort: a network blip on the typing indicator must not drop the message.
    try:
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
    except TelegramError as exc:
        logger.warning("Could not send typing indicator to chat %d: %s", chat_id, exc)

    try:
        reply = await turn
    except asyncio.CancelledError:
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise  # this handler itself was cancelled
        logger.warning("Shutting down before chat %d got its answer", chat_id)
        with contextlib.suppress(TelegramError):
            await update.message.reply_text(
                "Sidekick is shutting down before I could answer. Please ask again in a moment."
            )
        return
    except LLMUnavailableError as exc:
        await update.message.reply_text(str(exc))
        return
    except Exception:
        logger.exception("Agent error for chat %d", chat_id)
        await update.message.reply_text("Sorry, something went wrong. Please try again.")
        return

    # Also a task that shutdown can cancel: sending may wait between attempts.
    sending = _start_turn(context.bot_data, reply_safe(update.message, reply))
    try:
        await sending
    except asyncio.CancelledError:
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise
        logger.error("Shutting down before the reply to chat %d was sent", chat_id)
    except TelegramError:
        logger.exception("Could not send the reply to chat %d", chat_id)


# ---------------------------------------------------------------------------
# Shared bootstrap (used by both Telegram and web-only entry paths)
# ---------------------------------------------------------------------------


async def _run_mcp_subprocess(
    params: StdioServerParameters,
    session_ready: asyncio.Event,
    shutdown_event: asyncio.Event,
    bot_data: dict[str, Any],
) -> None:
    """Keep an MCP subprocess running for the bot's lifetime, restarting it if it dies.

    Runs as a background task. ``bot_data["mcp_session"]`` is one
    ``McpConnection`` that outlives every restart. A failure before the first
    subprocess is ready is raised, so a broken install fails at startup.
    """
    connection = McpConnection()
    bot_data["mcp_session"] = connection
    loop = asyncio.get_running_loop()
    delay = MCP_RESTART_DELAY_SECONDS

    while True:
        started = loop.time()
        error: Exception | None = None
        try:
            await _serve_mcp_session(params, connection, session_ready, shutdown_event)
        except Exception as exc:
            if not session_ready.is_set():
                raise
            error = exc
        if shutdown_event.is_set():
            return

        if loop.time() - started >= MCP_STABLE_SECONDS:
            delay = MCP_RESTART_DELAY_SECONDS
        logger.error(
            "MCP subprocess is down; calendar, task and memory tools are unavailable. "
            "Restarting in %.0fs",
            delay,
            exc_info=error,
        )
        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=delay)
            return
        except TimeoutError:
            delay = min(delay * 2, MCP_RESTART_MAX_DELAY_SECONDS)


async def _serve_mcp_session(
    params: StdioServerParameters,
    connection: McpConnection,
    session_ready: asyncio.Event,
    shutdown_event: asyncio.Event,
) -> None:
    """Run one MCP subprocess until it exits or shutdown is requested.

    stdio_client's anyio cancel scope must be entered and exited within the
    same task, so we hold it open here.
    """
    async with stdio_client(params) as (from_child, to_child):
        # ClientSession doesn't report that the child closed its stdout, so
        # pass its messages through a stream whose end we can see.
        relay_in, relay_out = anyio.create_memory_object_stream[SessionMessage | Exception](0)

        async def relay() -> None:
            try:
                async with relay_in:
                    async for message in from_child:
                        await relay_in.send(message)
            except (anyio.BrokenResourceError, anyio.ClosedResourceError):
                pass  # The session is already closing.

        async def start(session: ClientSession) -> None:
            async with asyncio.timeout(MCP_STARTUP_TIMEOUT_SECONDS):
                await session.initialize()
                # Fills the SDK's tool cache. Otherwise call_tool() may list the
                # tools after a call has run, and McpConnection would take a
                # failure of that for a call that was never sent.
                await session.list_tools()

        child_gone = asyncio.create_task(relay())
        shutdown = asyncio.create_task(shutdown_event.wait())
        starting: asyncio.Task[None] | None = None
        try:
            async with ClientSession(relay_out, to_child) as session:
                starting = asyncio.create_task(start(session))
                await asyncio.wait({starting, shutdown}, return_when=asyncio.FIRST_COMPLETED)
                if not starting.done():
                    return  # Shutdown requested; don't wait for a slow or stuck start.
                starting.result()
                connection.attach(session)
                if session_ready.is_set():
                    logger.info("MCP subprocess restarted")
                session_ready.set()
                await asyncio.wait({child_gone, shutdown}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            connection.detach()
            if starting is not None:
                starting.cancel()
            child_gone.cancel()
            shutdown.cancel()


async def _bootstrap_services(bot_data: dict[str, Any], bot: Bot | None) -> None:
    """Wire MCP + scheduler + agent + optional Slack + web into ``bot_data``.

    Used by both the Telegram entry (``post_init`` passes the PTB Bot) and the
    web-only entry (``bot=None``). When ``bot`` is None the scheduler still
    starts but the built-in delivery jobs that need a Telegram Bot are skipped.
    """
    logger.info("Starting Sidekick (%s mode)", "telegram" if bot else "web-only")
    # Read by services/system.py for the dashboard's uptime + platform status.
    bot_data["started_at"] = datetime.now(UTC)
    bot_data["telegram_enabled"] = bot is not None
    # Before anything reads it: a later TIMEZONE edit waits for a restart.
    runtime_config.pin_timezone()

    if bot is not None:
        warn_if_empty(_telegram_allowlist(), TELEGRAM_ALLOWED_ENV)

    # IMPORTANT: launch the MCP server via `-m sidekick.mcp_server`, not by
    # passing the script path. Running the .py file directly prepends
    # src/sidekick/ to sys.path, which makes our `sidekick/calendar/` package
    # shadow the stdlib `calendar` module — httpx → http.cookiejar →
    # calendar.timegm then explodes with a cryptic ImportError.
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "sidekick.mcp_server"],
        env=_build_mcp_env(),
    )

    session_ready = asyncio.Event()
    shutdown_event = bot_data.setdefault("shutdown_event", asyncio.Event())

    mcp_task = watch_task(
        asyncio.create_task(_run_mcp_subprocess(params, session_ready, shutdown_event, bot_data)),
        "mcp-subprocess",
    )
    bot_data["mcp_task"] = mcp_task

    # If the MCP subprocess crashes during startup, session_ready will never
    # be set — bound the wait so we surface the underlying error instead of
    # hanging the whole bot.
    try:
        await asyncio.wait_for(session_ready.wait(), timeout=MCP_STARTUP_TIMEOUT_SECONDS)
    except TimeoutError as wait_err:
        if mcp_task.done():
            exc = mcp_task.exception()
            if exc is not None:
                raise RuntimeError(f"MCP subprocess failed to start: {exc}") from exc
        raise RuntimeError("MCP subprocess did not become ready within 15s") from wait_err
    mcp_session = bot_data["mcp_session"]
    logger.info("MCP calendar server ready")

    scheduler = setup_scheduler(bot, mcp_session)
    bot_data["scheduler"] = scheduler

    llm: LLMClient
    try:
        llm = build_llm_client()
    except LLMConfigError as exc:
        # Keep going: the Settings page is where this gets fixed, and exiting
        # would take it down too.
        logger.exception("LLM client could not be built; chat is off until the settings are fixed")
        llm = UnavailableClient(str(exc))

    agent = SidekickAgent(
        mcp_session,
        scheduler=scheduler,
        bot=bot,
        llm=llm,
    )
    await agent.load_tools()
    bot_data["agent"] = agent
    logger.info("SidekickAgent ready with %d tools", len(agent.tools))

    load_custom_reminders(scheduler, agent)

    if slack_configured():
        slack_task = watch_task(asyncio.create_task(_run_slack(bot_data, agent)), "slack")
        bot_data["slack_task"] = slack_task
        logger.info("Slack adapter enabled")

    # Web dashboard. Default on, but if we're in web-only mode it's the only
    # chat surface — force it on even if the env var says otherwise.
    web_disabled_via_env = os.getenv("SIDEKICK_WEB_ENABLED", "true").lower() in {
        "0",
        "false",
        "no",
    }
    if bot is None and web_disabled_via_env:
        logger.warning(
            "SIDEKICK_WEB_ENABLED is off but Telegram is also off — forcing web on "
            "(otherwise there would be no chat interface at all)."
        )
        web_enabled = True
    else:
        web_enabled = not web_disabled_via_env

    if web_enabled:
        web_task = watch_task(asyncio.create_task(_run_web(bot_data)), "web-dashboard")
        bot_data["web_task"] = web_task
        logger.info("Web dashboard enabled")

    reminder_chat_id = os.getenv("REMINDER_CHAT_ID")
    if bot is not None and reminder_chat_id:
        # Background so a slow GitHub call never delays startup.
        bot_data["announce_task"] = watch_task(
            asyncio.create_task(announce.announce_if_updated(bot, int(reminder_chat_id))),
            "update-announcement",
        )

    logger.info("Sidekick is ready!")


async def _shutdown_services(bot_data: dict[str, Any]) -> None:
    """Tear down everything bootstrapped by ``_bootstrap_services``."""
    scheduler = bot_data.get("scheduler")
    if scheduler and scheduler.running:
        scheduler.shutdown(wait=False)

    slack_platform = bot_data.get("slack_platform")
    if slack_platform is not None:
        try:
            await slack_platform.stop()
        except Exception:
            logger.exception("Error stopping Slack platform")

    announce_task = bot_data.get("announce_task")
    if announce_task is not None and not announce_task.done():
        announce_task.cancel()

    web_task = bot_data.get("web_task")
    if web_task is not None and not web_task.done():
        web_task.cancel()
        try:
            await web_task
        except (asyncio.CancelledError, Exception):
            pass

    shutdown_event = bot_data.get("shutdown_event")
    if shutdown_event:
        shutdown_event.set()

    mcp_task = bot_data.get("mcp_task")
    if mcp_task and not mcp_task.done():
        try:
            await asyncio.wait_for(mcp_task, timeout=5.0)
        except (TimeoutError, Exception):
            mcp_task.cancel()

    logger.info("Sidekick shut down cleanly")


# ---------------------------------------------------------------------------
# Telegram startup / shutdown hooks
# ---------------------------------------------------------------------------


async def post_shutdown(application: AppT) -> None:
    """Clean up on shutdown."""
    await _shutdown_services(application.bot_data)


# How long shutdown waits for web requests in progress. aiohttp applies it twice
# (to finish, then to react to being cancelled), and stopping the MCP subprocess
# can take about 4 s more. `docker stop` kills us after 10 s in total.
WEB_SHUTDOWN_TIMEOUT_SECONDS = 2.0


async def _run_web(bot_data: dict[str, Any]) -> None:
    """Run the in-process admin dashboard + chat UI.

    Builds an aiohttp app sharing ``bot_data`` and serves it on the configured
    host/port (defaults to localhost:8080). Stays alive until the task is
    cancelled in ``_shutdown_services``.
    """
    from aiohttp import web as aiohttp_web

    from .calendar.chronary import ChronaryProvider
    from .storage.sqlite_memory import SQLiteMemoryStore
    from .storage.sqlite_tasks import SQLiteTaskStore
    from .web.auth import auth_token_problem, get_auth_token, is_loopback_host

    host, port = web_bind()

    # Defense in depth: never bind to a non-loopback interface without an
    # auth token. The dashboard exposes chat + task management — leaving
    # it open on the LAN with no auth would let any device on the network
    # impersonate the operator.
    if not is_loopback_host(host) and get_auth_token() is None:
        logger.error(
            "Refusing to start web dashboard on non-loopback host %r: give it a strong "
            "random SIDEKICK_WEB_AUTH_TOKEN, or bind to 127.0.0.1/localhost/::1.",
            host,
        )
        return

    token = get_auth_token()
    problem = auth_token_problem(token) if token is not None else None
    if problem is not None:
        logger.error(
            "Refusing to start web dashboard (SIDEKICK_WEB_AUTH_TOKEN): %s. "
            'Generate one with: python -c "import secrets; print(secrets.token_urlsafe(32))"',
            problem,
        )
        return

    # Web layer gets its own provider instances so the MCP subprocess's
    # store/provider stay isolated. SQLite WAL handles the concurrency.
    task_store = SQLiteTaskStore()
    try:
        calendar_provider: ChronaryProvider | None = ChronaryProvider()
    except KeyError:
        # CHRONARY_* env vars not configured — calendar routes will 503.
        calendar_provider = None
        logger.warning("CHRONARY_* env vars missing; calendar dashboard routes disabled")

    app = make_web_app(
        bot_data=bot_data,
        task_store=task_store,
        calendar_provider=calendar_provider,
        memory_store=SQLiteMemoryStore(),
    )
    runner = aiohttp_web.AppRunner(app, shutdown_timeout=WEB_SHUTDOWN_TIMEOUT_SECONDS)
    await runner.setup()
    bot_data["web_runner"] = runner

    site = aiohttp_web.TCPSite(runner, host, port)
    await site.start()
    logger.info("Web dashboard listening on http://%s:%d", host, port)

    # Keep the task alive until shutdown cancels us.
    try:
        while True:
            await asyncio.sleep(3600)
    except asyncio.CancelledError:
        await runner.cleanup()
        raise


async def _run_slack(bot_data: dict[str, Any], agent: SidekickAgent) -> None:
    """Spin up the Slack platform and route messages through the same agent."""
    from .platforms.slack import SlackPlatform

    platform = SlackPlatform()
    bot_data["slack_platform"] = platform

    async def slack_default(msg: IncomingMessage) -> str | None:
        try:
            return await agent.process_message(msg.chat_id, msg.text)
        except LLMUnavailableError as exc:
            return str(exc)
        except Exception:
            logger.exception("Slack agent error for chat %s", msg.chat_id)
            return "Sorry, something went wrong. Please try again."

    async def slack_reset(msg: IncomingMessage, args: list[str]) -> str:
        agent.clear_history(msg.chat_id)
        return "Conversation history cleared!"

    async def slack_get_id(msg: IncomingMessage, args: list[str]) -> str:
        return f"This chat's ID is: `{msg.chat_id}`"

    async def slack_personality(msg: IncomingMessage, args: list[str]) -> str:
        if not args:
            current = agent.personality or "default (friendly assistant)"
            presets = ", ".join(k for k in PERSONALITY_PRESETS if k != "default")
            return (
                f"Current personality: {current}\nUsage: /personality <style>\nPresets: {presets}"
            )
        label = agent.set_personality(" ".join(args))
        return f"Personality set to: {label}"

    platform.register_default_handler(slack_default)
    platform.register_command("reset", slack_reset)
    platform.register_command("get_id", slack_get_id)
    platform.register_command("personality", slack_personality)

    await platform.start()


# ---------------------------------------------------------------------------
# Web-only entry path (no Telegram token configured)
# ---------------------------------------------------------------------------


def _cancel_on_sigterm() -> None:
    """Make SIGTERM cancel the current task, as ``asyncio.run`` does for SIGINT.

    With no handler, SIGTERM (``docker stop``, systemd) is ignored when we are
    PID 1 and kills the process without any cleanup otherwise. PTB installs its
    own handlers in Telegram mode.
    """
    task = asyncio.current_task()
    assert task is not None

    def _on_sigterm() -> None:
        # A repeated signal must not interrupt the shutdown already under way.
        if not task.cancelling():
            task.cancel()

    try:
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, _on_sigterm)
    except NotImplementedError:
        pass  # Windows event loops don't support signal handlers.


async def _run_web_only() -> None:
    """Run Sidekick without Telegram. The web UI is the only chat surface."""
    _cancel_on_sigterm()
    bot_data: dict[str, Any] = {}
    try:
        await _bootstrap_services(bot_data, bot=None)
        # Block forever — services run as background tasks. Ctrl-C and SIGTERM
        # both cancel this task, which surfaces as CancelledError.
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        logger.info("Shutdown requested")
    finally:
        await _shutdown_services(bot_data)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

# Agent turns in progress for Telegram messages, in ``bot_data``.
TELEGRAM_TURNS_KEY = "telegram_turns"

# How long a turn may still run once shutdown starts. Kept short because the web
# app and the MCP subprocess need the rest of `docker stop`'s 10 s.
TURN_SHUTDOWN_GRACE_SECONDS = 1.5


class SidekickApplication(Application[Any, Any, Any, Any, Any, Any]):
    """PTB's application, adapted to an app that is more than a Telegram bot."""

    async def initialize(self) -> None:
        """Start everything else before the first contact with Telegram.

        PTB calls this again until Telegram answers, and ``post_init`` only after
        that, so an outage would keep the dashboard, web chat and Slack down too.
        """
        if not self.bot_data.get("services_started"):
            self.bot_data["services_started"] = True
            await _bootstrap_services(self.bot_data, self.bot)
        await super().initialize()

    async def stop(self) -> None:
        """PTB waits for every handler; don't let an LLM call hold up the shutdown."""
        reaper = asyncio.create_task(_cancel_turns(self.bot_data))
        try:
            await super().stop()
        finally:
            reaper.cancel()


async def _cancel_turns(bot_data: dict[str, Any]) -> None:
    """After the grace period, keep cancelling turns (queued messages can start more)."""
    await asyncio.sleep(TURN_SHUTDOWN_GRACE_SECONDS)
    while True:
        for turn in list(bot_data.get(TELEGRAM_TURNS_KEY) or ()):
            turn.cancel()
        await asyncio.sleep(0.1)


def main() -> None:
    # An error that ends the process (a rejected bot token, say) bypasses logging.
    install_redacting_excepthook()
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token:
        logger.info("Starting in web-only mode (no TELEGRAM_BOT_TOKEN)")
        try:
            asyncio.run(_run_web_only())
        except KeyboardInterrupt:
            logger.info("Sidekick stopped")
        return

    application = (
        Application.builder()
        .application_class(SidekickApplication)
        .token(token)
        # A slow turn must not hold up other chats, or /reset in its own.
        .concurrent_updates(True)
        # In groups, replies quote the message. Still send them if it was deleted.
        .defaults(Defaults(allow_sending_without_reply=True))
        .post_shutdown(post_shutdown)
        .build()
    )

    application.add_handler(CommandHandler("start", handle_start))
    application.add_handler(CommandHandler("reset", handle_reset))
    application.add_handler(CommandHandler("get_id", handle_get_id))
    application.add_handler(CommandHandler("version", handle_version))
    application.add_handler(CommandHandler("personality", handle_personality))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    logger.info("Starting polling...")
    # Keep retrying (with PTB's backoff) when Telegram can't be reached at
    # startup. The default (0 retries) exits on the first timeout, which would
    # also stop the dashboard and the Chronary webhook.
    application.run_polling(drop_pending_updates=True, bootstrap_retries=-1)


if __name__ == "__main__":
    main()
