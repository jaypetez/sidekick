"""Tests for the bot.py Telegram entry-point handlers.

These don't open a real bot connection — they construct synthetic Update objects
with mocked .message / .effective_chat / .reply_text and assert that handlers
do the right routing, calling `agent.clear_history`, `agent.set_personality`,
`agent.process_message`, etc.
"""

import asyncio
import json
import os
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram import User
from telegram.error import TimedOut

# bot.py reads env at import; provide a dummy token so import succeeds even when
# the host env doesn't set one.
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token-not-real")

from sidekick import bot as bot_module  # noqa: E402
from sidekick import ratelimit, runtime_config  # noqa: E402


@pytest.fixture(autouse=True)
def _allow_default_user(monkeypatch):
    """Default tests assume the synthetic user (id=7) is on the allowlist."""
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "7")
    ratelimit.reset_default_limiter()
    yield
    ratelimit.reset_default_limiter()


def _make_update(
    *,
    message_text: str | None = "hi",
    chat_id: int = 42,
    has_message: bool = True,
    has_chat: bool = True,
    user_id: int | None = 7,
) -> MagicMock:
    """Build a minimal Update-shaped mock for handler tests."""
    update = MagicMock()
    if has_message:
        update.message = MagicMock()
        update.message.text = message_text
        update.message.reply_text = AsyncMock()
    else:
        update.message = None
    if has_chat:
        update.effective_chat = SimpleNamespace(id=chat_id)
    else:
        update.effective_chat = None
    update.effective_user = (
        SimpleNamespace(id=user_id, username="tester") if user_id is not None else None
    )
    return update


def _make_context(agent: MagicMock, args: list[str] | None = None) -> MagicMock:
    """Build a minimal Context-shaped mock."""
    context = MagicMock()
    context.bot_data = {"agent": agent}
    context.args = args
    context.bot.send_chat_action = AsyncMock()
    return context


@pytest.mark.asyncio
async def test_handle_start_sends_intro():
    update = _make_update()
    context = _make_context(MagicMock())
    await bot_module.handle_start(update, context)
    update.message.reply_text.assert_awaited_once()
    body = update.message.reply_text.await_args.args[0]
    assert "Sidekick" in body
    assert "/reset" in body


@pytest.mark.asyncio
async def test_handle_reset_clears_history_and_replies():
    update = _make_update()
    agent = MagicMock()
    context = _make_context(agent)
    await bot_module.handle_reset(update, context)
    agent.clear_history.assert_called_once_with(42)
    update.message.reply_text.assert_awaited_once_with("Conversation history cleared!")


@pytest.mark.asyncio
async def test_handle_get_id_reports_chat_id():
    update = _make_update(chat_id=-100999)
    context = _make_context(MagicMock())
    await bot_module.handle_get_id(update, context)
    update.message.reply_text.assert_awaited_once()
    body = update.message.reply_text.await_args.args[0]
    assert "-100999" in body


@pytest.mark.asyncio
async def test_handle_version_reports_running_version():
    from sidekick import __version__

    update = _make_update()
    context = _make_context(MagicMock())
    await bot_module.handle_version(update, context)
    update.message.reply_text.assert_awaited_once_with(f"Sidekick {__version__}")


@pytest.mark.asyncio
async def test_handle_personality_no_args_shows_current_and_presets():
    update = _make_update()
    agent = MagicMock()
    agent.personality = ""
    context = _make_context(agent, args=[])
    await bot_module.handle_personality(update, context)
    body = update.message.reply_text.await_args.args[0]
    assert "Current personality" in body
    assert "snarky" in body  # preset list
    agent.set_personality.assert_not_called()


@pytest.mark.asyncio
async def test_handle_personality_with_args_sets_and_confirms():
    update = _make_update()
    agent = MagicMock()
    agent.set_personality.return_value = "pirate"
    context = _make_context(agent, args=["pirate"])
    await bot_module.handle_personality(update, context)
    agent.set_personality.assert_called_once_with("pirate")
    update.message.reply_text.assert_awaited_once_with("Personality set to: pirate")


@pytest.mark.asyncio
async def test_handle_message_routes_to_agent():
    update = _make_update(message_text="what's tomorrow?")
    agent = MagicMock()
    agent.process_message = AsyncMock(return_value="You have 2 things.")
    context = _make_context(agent)
    await bot_module.handle_message(update, context)
    agent.process_message.assert_awaited_once_with(42, "what's tomorrow?")
    update.message.reply_text.assert_awaited_once()
    call = update.message.reply_text.await_args
    body = call.args[0] if call.args else call.kwargs.get("text", "")
    assert "2 things" in body


@pytest.mark.asyncio
async def test_handle_message_survives_failed_typing_indicator():
    update = _make_update(message_text="what's tomorrow?")
    agent = MagicMock()
    agent.process_message = AsyncMock(return_value="You have 2 things.")
    context = _make_context(agent)
    context.bot.send_chat_action = AsyncMock(side_effect=TimedOut())
    await bot_module.handle_message(update, context)
    agent.process_message.assert_awaited_once_with(42, "what's tomorrow?")
    assert "2 things" in update.message.reply_text.await_args.kwargs["text"]


@pytest.mark.asyncio
async def test_stuck_turn_blocks_neither_other_chats_nor_shutdown(monkeypatch):
    monkeypatch.setattr(bot_module, "TURN_SHUTDOWN_GRACE_SECONDS", 0.05)
    answered = asyncio.Event()

    async def process_message(chat_id, text):
        if chat_id == 1:
            await asyncio.Event().wait()  # an LLM server that never answers
        answered.set()
        return "ok"

    agent = MagicMock(process_message=process_message)
    context = _make_context(agent)
    app = (
        bot_module.Application.builder()
        .application_class(bot_module.SidekickApplication)
        .token("123:test-token-not-real")
        .concurrent_updates(True)
        .build()
    )
    app.bot._bot_user = User(id=1, first_name="Sidekick", is_bot=True)  # as after get_me
    context.bot_data = app.bot_data
    app.bot_data["agent"] = agent
    stuck, other = _make_update(chat_id=1), _make_update(chat_id=2)

    async def process_update(update):
        await bot_module.handle_message(update, context)

    with (
        patch.object(type(app), "process_update", lambda self, update: process_update(update)),
        patch.object(type(app), "_check_initialized", lambda self: None),
    ):
        await app.start()
        await app.update_queue.put(stuck)
        await app.update_queue.put(other)
        await asyncio.wait_for(answered.wait(), 2)
        await asyncio.wait_for(app.stop(), 2)

    assert "shutting down" in stuck.message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_quick_messages_reach_the_agent_in_order():
    """The typing indicator is a network call, so it can finish in any order."""
    seen = []

    async def process_message(chat_id, text):
        seen.append(text)
        return "ok"

    context = _make_context(MagicMock(process_message=process_message))
    delays = iter([0.05, 0])

    async def typing(**_kwargs):
        await asyncio.sleep(next(delays))

    context.bot.send_chat_action = typing
    await asyncio.gather(
        bot_module.handle_message(_make_update(message_text="first"), context),
        bot_module.handle_message(_make_update(message_text="second"), context),
    )
    assert seen == ["first", "second"]


@pytest.mark.asyncio
async def test_handle_message_skips_when_no_text():
    update = _make_update(message_text=None)
    agent = MagicMock()
    agent.process_message = AsyncMock()
    context = _make_context(agent)
    await bot_module.handle_message(update, context)
    agent.process_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_handle_message_replies_apology_on_agent_failure():
    update = _make_update(message_text="oops")
    agent = MagicMock()
    agent.process_message = AsyncMock(side_effect=RuntimeError("boom"))
    context = _make_context(agent)
    await bot_module.handle_message(update, context)
    body = update.message.reply_text.await_args.args[0]
    assert "something went wrong" in body.lower()


def test_main_runs_web_only_when_token_blank(monkeypatch):
    """Blank/missing TELEGRAM_BOT_TOKEN → asyncio.run(_run_web_only()), not a ValueError."""
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    with (
        patch("sidekick.bot.asyncio.run") as fake_run,
        patch("sidekick.bot._run_web_only") as fake_web_only,
    ):
        fake_web_only.return_value = MagicMock()  # coroutine-like sentinel
        bot_module.main()
    fake_run.assert_called_once()
    fake_web_only.assert_called_once()


def test_main_runs_web_only_when_token_whitespace(monkeypatch):
    """Whitespace-only token is treated as unset."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "   ")
    with patch("sidekick.bot.asyncio.run") as fake_run, patch("sidekick.bot._run_web_only"):
        bot_module.main()
    fake_run.assert_called_once()


def test_main_builds_application_and_starts_polling(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token-not-real")
    fake_app = MagicMock()
    fake_builder = MagicMock()
    fake_builder.application_class.return_value = fake_builder
    fake_builder.token.return_value = fake_builder
    fake_builder.concurrent_updates.return_value = fake_builder
    fake_builder.defaults.return_value = fake_builder
    fake_builder.post_shutdown.return_value = fake_builder
    fake_builder.build.return_value = fake_app

    with patch("sidekick.bot.Application") as application_cls:
        application_cls.builder.return_value = fake_builder
        bot_module.main()

    fake_builder.token.assert_called_once_with("test-token-not-real")
    fake_app.add_handler.assert_called()  # CommandHandler + MessageHandler entries
    # bootstrap_retries=-1: a Telegram blip at startup must not crash-loop the bot.
    fake_app.run_polling.assert_called_once_with(drop_pending_updates=True, bootstrap_retries=-1)


@pytest.mark.asyncio
async def test_services_start_once_even_if_telegram_is_unreachable(monkeypatch):
    bootstrap = AsyncMock()
    monkeypatch.setattr(bot_module, "_bootstrap_services", bootstrap)
    app = (
        bot_module.Application.builder()
        .application_class(bot_module.SidekickApplication)
        .token("123:test-token-not-real")
        .build()
    )
    with patch.object(type(app.bot), "initialize", AsyncMock(side_effect=TimedOut())):
        for _ in range(2):  # PTB's bootstrap retries
            with pytest.raises(TimedOut):
                await app.initialize()
    bootstrap.assert_awaited_once_with(app.bot_data, app.bot)


@pytest.mark.asyncio
async def test_post_shutdown_stops_scheduler_and_signals_mcp(monkeypatch):
    application = MagicMock()
    scheduler = MagicMock()
    scheduler.running = True
    shutdown_event = MagicMock()
    mcp_task = MagicMock()
    mcp_task.done.return_value = False
    application.bot_data = {
        "scheduler": scheduler,
        "shutdown_event": shutdown_event,
        "mcp_task": mcp_task,
        "slack_platform": None,
    }

    # Patch asyncio.wait_for so it returns immediately.
    async def _fake_wait_for(awaitable, timeout):
        return None

    monkeypatch.setattr("sidekick.bot.asyncio.wait_for", _fake_wait_for)

    await bot_module.post_shutdown(application)

    scheduler.shutdown.assert_called_once_with(wait=False)
    shutdown_event.set.assert_called_once()


# ---------------------------------------------------------------------------
# Bootstrap + web-only mode
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bootstrap_services_wires_components(monkeypatch):
    """_bootstrap_services should set scheduler, agent, mcp_task, web_task in bot_data."""
    bot_data: dict = {}

    # Stub _run_mcp_subprocess: pretend the MCP session arrives instantly.
    async def fake_mcp(params, session_ready, shutdown_event, data):
        data["mcp_session"] = MagicMock()
        session_ready.set()
        await shutdown_event.wait()

    monkeypatch.setattr("sidekick.bot._run_mcp_subprocess", fake_mcp)

    fake_scheduler = MagicMock()
    monkeypatch.setattr("sidekick.bot.setup_scheduler", MagicMock(return_value=fake_scheduler))
    monkeypatch.setattr("sidekick.bot.load_custom_reminders", MagicMock())

    fake_agent = MagicMock()
    fake_agent.load_tools = AsyncMock()
    fake_agent.tools = []
    monkeypatch.setattr("sidekick.bot.SidekickAgent", MagicMock(return_value=fake_agent))

    # Web task: replace with a fast no-op so the bootstrap doesn't hang the test.
    async def fake_web(data):
        return None

    monkeypatch.setattr("sidekick.bot._run_web", fake_web)
    # Make sure slack stays off.
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)

    await bot_module._bootstrap_services(bot_data, bot=None)

    assert bot_data["scheduler"] is fake_scheduler
    assert bot_data["agent"] is fake_agent
    assert "mcp_task" in bot_data
    assert "web_task" in bot_data

    # A TIMEZONE saved while running waits for a restart, so every component
    # agrees with the calendar providers built at startup.
    at_startup = runtime_config.timezone_name()
    runtime_config.set_value("TIMEZONE", "Asia/Tokyo")
    assert runtime_config.timezone_name() == at_startup != "Asia/Tokyo"


@pytest.mark.asyncio
async def test_bootstrap_services_forces_web_on_in_web_only_mode(monkeypatch):
    """When bot=None and SIDEKICK_WEB_ENABLED=false, web is forced on anyway."""
    bot_data: dict = {}

    async def fake_mcp(params, session_ready, shutdown_event, data):
        data["mcp_session"] = MagicMock()
        session_ready.set()
        await shutdown_event.wait()

    monkeypatch.setattr("sidekick.bot._run_mcp_subprocess", fake_mcp)
    monkeypatch.setattr("sidekick.bot.setup_scheduler", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr("sidekick.bot.load_custom_reminders", MagicMock())

    fake_agent = MagicMock()
    fake_agent.load_tools = AsyncMock()
    fake_agent.tools = []
    monkeypatch.setattr("sidekick.bot.SidekickAgent", MagicMock(return_value=fake_agent))

    async def fake_web(data):
        return None

    monkeypatch.setattr("sidekick.bot._run_web", fake_web)
    monkeypatch.setenv("SIDEKICK_WEB_ENABLED", "false")
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)

    await bot_module._bootstrap_services(bot_data, bot=None)

    # Web is critical in web-only mode — must be forced on even with env=false.
    assert "web_task" in bot_data


@pytest.mark.asyncio
async def test_bootstrap_services_surfaces_mcp_startup_failure(monkeypatch):
    """If the MCP subprocess crashes before signaling readiness, the bootstrap
    must raise a RuntimeError that names the original failure rather than
    hanging on session_ready.wait()."""
    bot_data: dict = {}

    async def fake_mcp(params, session_ready, shutdown_event, data):
        raise RuntimeError("mcp died on import")

    monkeypatch.setattr("sidekick.bot._run_mcp_subprocess", fake_mcp)

    with pytest.raises(RuntimeError, match="MCP subprocess failed to start"):
        await bot_module._bootstrap_services(bot_data, bot=None)


@pytest.mark.asyncio
async def test_bootstrap_services_spawns_mcp_via_module_flag(monkeypatch):
    """MCP subprocess must be spawned via ``-m sidekick.mcp_server``, not by
    passing the script path directly. Otherwise Python prepends
    ``src/sidekick/`` to sys.path and ``sidekick/calendar/`` shadows the
    stdlib ``calendar`` module — breaking httpx's cookiejar import.
    """
    captured_params = {}
    bot_data: dict = {}

    async def fake_mcp(params, session_ready, shutdown_event, data):
        captured_params["params"] = params
        data["mcp_session"] = MagicMock()
        session_ready.set()
        await shutdown_event.wait()

    monkeypatch.setattr("sidekick.bot._run_mcp_subprocess", fake_mcp)
    monkeypatch.setattr("sidekick.bot.setup_scheduler", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr("sidekick.bot.load_custom_reminders", MagicMock())
    fake_agent = MagicMock()
    fake_agent.load_tools = AsyncMock()
    fake_agent.tools = []
    monkeypatch.setattr("sidekick.bot.SidekickAgent", MagicMock(return_value=fake_agent))

    async def fake_web(data):
        return None

    monkeypatch.setattr("sidekick.bot._run_web", fake_web)
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)

    await bot_module._bootstrap_services(bot_data, bot=None)

    params = captured_params["params"]
    # The args must invoke the MCP server as a module, not as a script.
    assert params.args[:2] == ["-m", "sidekick.mcp_server"]


def test_main_redacts_uncaught_tracebacks(monkeypatch, capsys):
    """A token Telegram rejects must not reach stderr when the process exits."""
    import sys

    monkeypatch.setattr(sys, "excepthook", sys.__excepthook__)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    with patch.object(bot_module, "_run_web_only", new=MagicMock()), patch("asyncio.run"):
        bot_module.main()
    exc = RuntimeError("The token `not-a-real-token` was rejected by the server.")
    sys.excepthook(RuntimeError, exc, None)
    err = capsys.readouterr().err
    assert "was rejected by the server." in err
    assert "not-a-real-token" not in err


@pytest.mark.asyncio
async def test_bootstrap_starts_web_when_llm_cannot_be_built(monkeypatch):
    """A broken LLM config must not take down the dashboard that can fix it."""

    from aiohttp.test_utils import TestClient, TestServer

    from sidekick import runtime_config
    from sidekick.services import settings as settings_service
    from sidekick.services import system as system_service
    from sidekick.web import make_app

    bot_data: dict = {}

    async def fake_mcp(params, session_ready, shutdown_event, data):
        session = MagicMock()
        session.list_tools = AsyncMock(return_value=SimpleNamespace(tools=[]))
        data["mcp_session"] = session
        session_ready.set()
        await shutdown_event.wait()

    async def fake_web(data):
        return None

    monkeypatch.setattr("sidekick.bot._run_mcp_subprocess", fake_mcp)
    monkeypatch.setattr("sidekick.bot.setup_scheduler", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr("sidekick.bot.load_custom_reminders", MagicMock())
    monkeypatch.setattr("sidekick.bot._run_web", fake_web)
    for key in ("ANTHROPIC_API_KEY", "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    runtime_config.set_value("LLM_PROVIDER", "anthropic")

    await bot_module._bootstrap_services(bot_data, bot=None)

    assert "web_task" in bot_data
    agent = bot_data["agent"]
    assert (await system_service.overview(bot_data))["llm"]["provider"] is None

    app = make_app(bot_data=bot_data, task_store=MagicMock(), calendar_provider=MagicMock())
    async with TestClient(TestServer(app)) as client:
        csrf = (await (await client.get("/_csrf")).json())["csrf"]
        resp = await client.post("/api/chat", json={"text": "hi"}, headers={"X-CSRF-Token": csrf})
        assert resp.status == 502
        assert "ANTHROPIC_API_KEY is not set" in (await resp.json())["error"]["message"]

    # Telegram gets the reason too, not a generic "try again".
    update = _make_update()
    context = MagicMock()
    context.bot_data = bot_data
    context.bot.send_chat_action = AsyncMock()
    await bot_module.handle_message(update, context)
    assert "ANTHROPIC_API_KEY is not set" in update.message.reply_text.await_args.args[0]

    # Fixing the setting brings chat back without a restart.
    result = await settings_service.update({"ANTHROPIC_API_KEY": "sk-test"}, agent=agent)
    assert result["llm_reloaded"] is True
    assert type(agent.llm).__name__ == "AnthropicClient"

    bot_data["shutdown_event"].set()
    await bot_data["mcp_task"]


@pytest.mark.asyncio
async def test_group_reply_is_sent_even_if_the_question_was_deleted(monkeypatch):
    """Group replies quote the message, which Telegram refuses once it is gone."""
    from telegram import Chat, Message, User
    from telegram.request import HTTPXRequest

    from sidekick.telegram_format import reply_safe

    started = []
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "12345:test-token-not-real")
    monkeypatch.setattr(
        bot_module.SidekickApplication, "run_polling", lambda self, **_kw: started.append(self)
    )
    bot_module.main()

    sent = []

    async def do_request(_self, url, method, request_data=None, **_kwargs):
        sent.append(request_data.parameters)
        chat = {"id": -100, "type": "supergroup", "title": "Family"}
        body = {"ok": True, "result": {"message_id": 2, "date": 0, "chat": chat, "text": "x"}}
        return 200, json.dumps(body).encode()

    monkeypatch.setattr(HTTPXRequest, "do_request", do_request)
    question = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=-100, type="supergroup", title="Family"),
        from_user=User(id=5, first_name="A", is_bot=False),
        text="what's on today?",
    )
    question.set_bot(started[0].bot)

    await reply_safe(question, "Nothing.")

    assert sent[0]["reply_parameters"] == {"message_id": 1, "allow_sending_without_reply": True}
