"""End-to-end tests for POST /webhooks/chronary through the full middleware stack."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter

from sidekick import runtime_config
from sidekick.reminders import update_reminder
from sidekick.web import make_app
from sidekick.web.handlers import webhooks as handler
from sidekick.web.handlers.webhooks import WEBHOOK_TASKS_KEY
from sidekick.webhooks import WEBHOOK_PATH, DeliveryLog

from ..webhook_helpers import CALENDAR_ID, SECRET, reminder_payload, signed


@pytest.fixture
def webhook_env(monkeypatch):
    monkeypatch.setenv("CHRONARY_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("CHRONARY_CALENDAR_ID", CALENDAR_ID)
    monkeypatch.setenv("REMINDER_CHAT_ID", "-100123")
    monkeypatch.setenv("TIMEZONE", "UTC")
    monkeypatch.setenv("PRE_EVENT_SOURCE", "webhook")


@pytest.fixture
def bot(bot_data):
    bot_data["agent"].bot.send_message = AsyncMock()
    return bot_data["agent"].bot


async def _make_client(aiohttp_client, bot_data):
    log = DeliveryLog(conn=sqlite3.connect(":memory:", check_same_thread=False))
    return await aiohttp_client(make_app(bot_data=bot_data, webhook_log=log))


@pytest_asyncio.fixture
async def hook_client(aiohttp_client, bot_data, webhook_env, bot):
    return await _make_client(aiohttp_client, bot_data)


async def _drain(client) -> None:
    tasks = list(client.server.app.get(WEBHOOK_TASKS_KEY) or ())
    if tasks:
        await asyncio.gather(*tasks)


async def _post(client, payload=None, **kw):
    body, headers = signed(payload or reminder_payload(), **kw)
    return await client.post(WEBHOOK_PATH, data=body, headers=headers)


@pytest.mark.asyncio
async def test_signed_reminder_is_delivered_to_telegram(hook_client, bot):
    resp = await _post(hook_client)
    assert resp.status == 200
    assert (await resp.json())["status"] == "accepted"
    await _drain(hook_client)
    bot.send_message.assert_awaited_once()
    kwargs = bot.send_message.await_args.kwargs
    assert kwargs["chat_id"] == -100123
    assert "Strategy sync" in kwargs["text"]


@pytest.mark.asyncio
async def test_duplicate_delivery_sends_once(hook_client, bot):
    """Chronary retries with the same X-Delivery-Id until it sees a 2xx."""
    first = await _post(hook_client, delivery_id="whd_same")
    second = await _post(hook_client, delivery_id="whd_same")
    await _drain(hook_client)
    assert first.status == second.status == 200
    assert (await second.json())["status"] == "duplicate"
    assert bot.send_message.await_count == 1


@pytest.mark.asyncio
async def test_paused_by_the_user_acks_without_sending(hook_client, bot, bot_data, monkeypatch):
    monkeypatch.setenv("PRE_EVENT_SOURCE", "webhook")
    job = MagicMock(id="pre_event_check", next_run_time=None)
    bot_data["scheduler"].get_job.return_value = job
    agent = bot_data["agent"]

    update_reminder(bot_data["scheduler"], agent, "pre_event_check", enabled=False)
    resp = await _post(hook_client, delivery_id="whd_paused")
    await _drain(hook_client)
    assert resp.status == 200
    bot.send_message.assert_not_awaited()

    # `sidekick-webhook test` reports success, so its message has to arrive.
    await _post(hook_client, delivery_id="whd_test", test=True)
    await _drain(hook_client)
    bot.send_message.assert_awaited_once()
    bot.send_message.reset_mock()

    update_reminder(bot_data["scheduler"], agent, "pre_event_check", enabled=True)
    bot_data["scheduler"].resume_job.assert_not_called()  # no polling alongside webhooks
    await _post(hook_client, delivery_id="whd_resumed")
    await _drain(hook_client)
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_sample_test_delivery_reaches_telegram(hook_client, bot):
    sample = reminder_payload(event_id="evt_test", calendar_id="cal_test")
    resp = await _post(hook_client, sample, delivery_id="whd_sample", test=True)
    assert resp.status == 200
    await _drain(hook_client)
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("start", "end", "announced"),
    [
        ("2026-11-19T00:00:00Z", "2026-11-20T00:00:00Z", False),
        ("2026-11-19T00:00:00.000Z", "2026-11-22T00:00:00.000Z", False),
        ("2026-11-19T00:00:00Z", "2026-11-19T01:00:00Z", True),  # 4 PM in Los Angeles
        ("2026-11-19T08:00:00Z", "2026-11-20T08:00:00Z", True),
    ],
)
async def test_all_day_events_are_not_announced(hook_client, bot, start, end, announced):
    resp = await _post(hook_client, reminder_payload(start_time=start, end_time=end))
    assert resp.status == 200
    await _drain(hook_client)
    assert bot.send_message.await_count == announced


@pytest.mark.asyncio
async def test_webhook_stays_quiet_while_polling_is_on(hook_client, bot):
    """Both would announce the same event."""
    runtime_config.set_value("PRE_EVENT_SOURCE", "poll")
    resp = await _post(hook_client, delivery_id="whd_poll")
    assert resp.status == 200  # acknowledged, so Chronary doesn't retry it
    await _drain(hook_client)
    bot.send_message.assert_not_awaited()

    await _post(hook_client, delivery_id="whd_poll_test", test=True)
    await _drain(hook_client)
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_zero_lead_time_stops_webhook_reminders(hook_client, bot):
    """0 turns reminders off live; a later non-zero value turns them back on."""
    runtime_config.set_value("PRE_EVENT_REMINDER_MINUTES", "0")
    resp = await _post(hook_client, delivery_id="whd_off")
    assert resp.status == 200  # acknowledged, so Chronary doesn't retry it
    assert (await resp.json())["status"] == "disabled"
    await _drain(hook_client)
    bot.send_message.assert_not_awaited()

    # `sidekick-webhook test` reports success, so its message has to arrive.
    resp = await _post(hook_client, delivery_id="whd_test", test=True)
    assert (await resp.json())["status"] == "accepted"
    await _drain(hook_client)
    bot.send_message.assert_awaited_once()
    bot.send_message.reset_mock()

    runtime_config.set_value("PRE_EVENT_REMINDER_MINUTES", "20")
    await _post(hook_client, delivery_id="whd_on")
    await _drain(hook_client)
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_unsigned_request_rejected(hook_client, bot):
    resp = await hook_client.post(WEBHOOK_PATH, json=reminder_payload())
    assert resp.status == 401
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_wrong_secret_rejected(hook_client, bot):
    resp = await _post(hook_client, secret="whsec_guess")
    assert resp.status == 401


@pytest.mark.asyncio
async def test_other_calendar_ack_without_sending(hook_client, bot):
    resp = await _post(hook_client, reminder_payload(calendar_id="cal_other"))
    assert resp.status == 204
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_signed_garbage_is_400(hook_client):
    resp = await _post(hook_client, b'{"title": "no event id"}')
    assert resp.status == 400


@pytest.mark.asyncio
async def test_oversized_body_is_413(hook_client):
    body, headers = signed(b'{"pad": "' + b"x" * 70_000 + b'"}')
    resp = await hook_client.post(WEBHOOK_PATH, data=body, headers=headers)
    assert resp.status == 413


async def _in_pieces(*pieces: bytes):
    for piece in pieces:
        yield piece
        await asyncio.sleep(0.05)  # let the server read this piece on its own


@pytest.mark.asyncio
@pytest.mark.parametrize("declare_length", [True, False])
async def test_body_split_across_reads_is_accepted(hook_client, bot, declare_length):
    body, headers = signed(reminder_payload())
    if declare_length:
        headers["Content-Length"] = str(len(body))
    resp = await hook_client.post(
        WEBHOOK_PATH, data=_in_pieces(body[:20], body[20:50], body[50:]), headers=headers
    )
    assert resp.status == 200
    await _drain(hook_client)
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_oversized_chunked_body_is_413(hook_client):
    """No Content-Length to check up front: the cap applies while reading."""
    piece = b"x" * 30_000
    _, headers = signed(b"{}")
    resp = await hook_client.post(
        WEBHOOK_PATH, data=_in_pieces(piece, piece, piece), headers=headers
    )
    assert resp.status == 413


@pytest.mark.asyncio
async def test_route_absent_without_secret(aiohttp_client, bot_data, monkeypatch):
    monkeypatch.delenv("CHRONARY_WEBHOOK_SECRET", raising=False)
    client = await _make_client(aiohttp_client, bot_data)
    resp = await _post(client)
    assert resp.status == 404


@pytest.mark.asyncio
async def test_exempt_from_auth_csrf_and_host_check(
    aiohttp_client, bot_data, webhook_env, bot, monkeypatch
):
    """Chronary has no session, CSRF token or bearer, and a tunnel sends its
    public Host — the signature alone must be enough."""
    monkeypatch.setenv("SIDEKICK_WEB_AUTH_TOKEN", "a-long-dashboard-token-123")
    client = await _make_client(aiohttp_client, bot_data)
    body, headers = signed(reminder_payload())
    headers["Host"] = "hooks.example.com"
    resp = await client.post(WEBHOOK_PATH, data=body, headers=headers)
    assert resp.status == 200

    # ...while the rest of the dashboard still demands auth.
    assert (await client.post("/chat/reset")).status in (401, 403)


@pytest.mark.asyncio
async def test_host_check_still_applies_elsewhere_with_auth_off(
    aiohttp_client, bot_data, webhook_env, bot, monkeypatch
):
    monkeypatch.delenv("SIDEKICK_WEB_AUTH_TOKEN", raising=False)
    client = await _make_client(aiohttp_client, bot_data)
    body, headers = signed(reminder_payload())
    headers["Host"] = "hooks.example.com"
    assert (await client.post(WEBHOOK_PATH, data=body, headers=headers)).status == 200
    assert (await client.get("/_csrf", headers={"Host": "hooks.example.com"})).status == 421


@pytest.mark.asyncio
async def test_exemption_is_exact_path(hook_client):
    body, headers = signed(reminder_payload())
    resp = await hook_client.post(WEBHOOK_PATH + "x", data=body, headers=headers)
    assert resp.status in (403, 404)  # CSRF still applies; no such route


@pytest.mark.asyncio
async def test_web_only_mode_acks_without_bot(aiohttp_client, bot_data, webhook_env):
    bot_data["agent"].bot = None
    client = await _make_client(aiohttp_client, bot_data)
    resp = await _post(client)
    await _drain(client)
    assert resp.status == 200


@pytest.mark.asyncio
async def test_health_reports_last_delivery(hook_client):
    before = await (await hook_client.get("/api/health")).json()
    assert before["data"]["webhook"]["configured"] is True
    assert before["data"]["webhook"]["last_received_at"] is None
    await _post(hook_client)
    after = await (await hook_client.get("/api/health")).json()
    assert after["data"]["webhook"]["last_received_at"] is not None


@pytest.mark.asyncio
async def test_secret_file_fallback(aiohttp_client, bot_data, bot, monkeypatch, tmp_path):
    """sidekick-webhook register stores the secret in a 0600 file; the route
    must accept deliveries with only that file configured."""
    monkeypatch.delenv("CHRONARY_WEBHOOK_SECRET", raising=False)
    monkeypatch.setenv("SIDEKICK_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CHRONARY_CALENDAR_ID", CALENDAR_ID)
    monkeypatch.setenv("REMINDER_CHAT_ID", "-100123")
    monkeypatch.setenv("PRE_EVENT_SOURCE", "webhook")
    (tmp_path / "chronary_webhook.secret").write_text(SECRET + "\n")
    client = await _make_client(aiohttp_client, bot_data)
    resp = await _post(client)
    await _drain(client)
    assert resp.status == 200
    bot.send_message.assert_awaited_once()


# --- retrying a failed Telegram send ---------------------------------------------


def _starting_in(**delta):
    return reminder_payload(start_time=(datetime.now(UTC) + timedelta(**delta)).isoformat())


@pytest.fixture
def fast_retries(monkeypatch):
    monkeypatch.setattr(handler, "RETRY_FIRST_DELAY_SECONDS", 0.01)
    monkeypatch.setattr(handler, "RETRY_MAX_DELAY_SECONDS", 0.02)


@pytest.mark.asyncio
async def test_temporary_telegram_error_is_retried(hook_client, bot, fast_retries):
    bot.send_message.side_effect = [NetworkError("down"), NetworkError("down"), None]
    resp = await _post(hook_client, _starting_in(minutes=30))
    assert (await resp.json())["status"] == "accepted"
    # Chronary retrying meanwhile must not start a second send.
    again = await _post(hook_client, _starting_in(minutes=30))
    assert (await again.json())["status"] == "duplicate"
    await _drain(hook_client)
    assert bot.send_message.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("as_timedelta", [False, True])
async def test_flood_control_delay_is_honoured(
    hook_client, bot, fast_retries, monkeypatch, as_timedelta
):
    if as_timedelta:
        monkeypatch.setenv("PTB_TIMEDELTA", "true")
    bot.send_message.side_effect = [RetryAfter(1), None]
    loop = asyncio.get_running_loop()
    await _post(hook_client, _starting_in(minutes=30))
    began = loop.time()
    await _drain(hook_client)
    assert bot.send_message.await_count == 2
    assert loop.time() - began > 0.9


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [Forbidden("bot was blocked"), BadRequest("chat not found")])
async def test_permanent_error_is_not_retried(hook_client, bot, fast_retries, caplog, error):
    bot.send_message.side_effect = error
    await _post(hook_client, _starting_in(minutes=30))
    await asyncio.sleep(0.1)  # long enough for several (fast) retries
    assert not hook_client.server.app[WEBHOOK_TASKS_KEY]
    assert "webhook-delivery:whd_1' crashed" in caplog.text
    # BadRequest: once as MarkdownV2, once as plain text.
    assert bot.send_message.await_count == (2 if isinstance(error, BadRequest) else 1)


@pytest.mark.asyncio
async def test_retries_stop_after_the_window(hook_client, bot, fast_retries, monkeypatch, caplog):
    monkeypatch.setattr(handler, "RETRY_WINDOW_SECONDS", 0.1)
    bot.send_message.side_effect = NetworkError("down")
    await _post(hook_client, _starting_in(minutes=30))
    await asyncio.wait_for(_drain(hook_client), 5)
    assert 2 <= bot.send_message.await_count <= 11
    assert "Giving up on reminder" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "error"),
    [
        (_starting_in(minutes=-5), NetworkError("down")),  # already started
        (_starting_in(minutes=2), RetryAfter(300)),  # would be sent after the start
    ],
)
async def test_no_retry_once_the_event_has_started(hook_client, bot, fast_retries, payload, error):
    bot.send_message.side_effect = error
    await _post(hook_client, payload)
    await asyncio.wait_for(_drain(hook_client), 5)
    assert bot.send_message.await_count == 1


@pytest.mark.asyncio
async def test_recurring_event_is_retried_until_this_occurrence(hook_client, bot, fast_retries):
    bot.send_message.side_effect = [NetworkError("down"), None]
    occurrence = _starting_in(minutes=30)["start_time"]
    await _post(hook_client, reminder_payload(occurrence_start=occurrence))  # old start_time
    await _drain(hook_client)
    assert bot.send_message.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("turned_off_by", ["pause", "lead time 0"])
@pytest.mark.parametrize("is_test", [False, True])
async def test_turning_alerts_off_stops_a_waiting_retry(
    hook_client, bot, fast_retries, turned_off_by, is_test
):
    async def fail_then_turn_off(**_):
        bot.send_message.side_effect = None
        if turned_off_by == "pause":
            runtime_config.set_builtin_paused("pre_event_check", True)
        else:
            runtime_config.set_value("PRE_EVENT_REMINDER_MINUTES", "0")
        raise NetworkError("down")

    bot.send_message.side_effect = fail_then_turn_off
    await _post(hook_client, _starting_in(minutes=30), test=is_test)
    await _drain(hook_client)
    assert bot.send_message.await_count == (2 if is_test else 1)


@pytest.mark.asyncio
async def test_shutdown_cancels_a_waiting_retry(hook_client, bot):
    bot.send_message.side_effect = NetworkError("down")
    await _post(hook_client, _starting_in(minutes=30))
    await asyncio.sleep(0.05)
    (task,) = hook_client.server.app[WEBHOOK_TASKS_KEY]
    await hook_client.close()
    assert task.cancelled()
